import hashlib
import json
import os
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connections
from django.db import transaction
from django.utils import timezone

from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_coordination_models import OcrMutationTarget
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt

MAXIMUM_GENERATION = 9007199254740991
APPLICATION_PROTOCOL = "i7-canonical-evidence/1"
_current = ContextVar("ocr_mutation", default=None)


class CoordinationConflict(DeliveryConflict):
    pass


class CoordinationStore:
    def __init__(self, using="default"):
        self.using = using

    def begin_mutation(self, document_ids, *, kind):
        return self._begin(document_ids, kind=kind, advance=True)

    def begin_intake(self):
        if connections[self.using].in_atomic_block:
            raise CoordinationConflict("G1_TRANSACTION_ORDER")
        token = uuid4()
        OcrMutation.objects.using(self.using).create(
            token=token,
            roots=[],
            generations={},
            kind="legacy-intake",
            evidence={"process": process_identity()},
        )
        return token

    def bind_created_root(self, token, root_pk):
        if not connections[self.using].in_atomic_block:
            raise CoordinationConflict("G1_CREATION_TRANSACTION_REQUIRED")
        if OcrMutationTarget.objects.using(self.using).filter(pk=root_pk).exists():
            raise CoordinationConflict("G1_ROOT_ALREADY_BOUND")
        targets = self._targets([root_pk])
        mutation = (
            OcrMutation.objects.using(self.using).select_for_update().get(pk=token)
        )
        if (
            mutation.kind != "legacy-intake"
            or mutation.state != "owned"
            or mutation.roots
        ):
            raise CoordinationConflict("G1_ROOT_SET_EXPANSION")
        target = targets[0]
        target.generation = 1
        target.owner_token = token
        target.phase = "mutation"
        target.save(using=self.using)
        mutation.roots = [root_pk]
        mutation.generations = {str(root_pk): 1}
        mutation.save(using=self.using)

    def _roots(self, document_ids):
        from documents.models import Document

        ids = tuple(document_ids)
        return sorted(
            {
                root or pk
                for pk, root in Document.global_objects.using(self.using)
                .filter(pk__in=ids)
                .values_list("pk", "root_document_id")
            }
            | set(
                OcrMutationTarget.objects.using(self.using)
                .filter(pk__in=ids)
                .values_list("pk", flat=True),
            ),
        )

    def _targets(self, roots):
        rows = []
        for root in sorted(set(roots)):
            OcrMutationTarget.objects.using(self.using).get_or_create(pk=root)
            rows.append(
                OcrMutationTarget.objects.using(self.using)
                .select_for_update()
                .get(pk=root),
            )
        return rows

    def _begin(self, document_ids, *, kind, advance, admission=False):
        if connections[self.using].in_atomic_block:
            raise CoordinationConflict("G1_TRANSACTION_ORDER")
        ids = tuple(document_ids)
        roots = self._roots(ids)
        if not roots:
            raise CoordinationConflict("G1_TARGET_MISSING")
        token = uuid4()
        with transaction.atomic(using=self.using):
            targets = self._targets(roots)
            if roots != self._roots(ids):
                raise CoordinationConflict("G1_MEMBERSHIP_CHANGED")
            for target in targets:
                if admission and target.admission_frozen:
                    raise CoordinationConflict("G1_ADMISSION_FROZEN")
                if target.owner_token is not None:
                    raise CoordinationConflict("G1_TARGET_OWNED")
                if advance and target.generation >= MAXIMUM_GENERATION:
                    raise CoordinationConflict("G1_GENERATION_EXHAUSTED")
                target.owner_token = token
                target.phase = "mutation" if advance else "snapshot"
                if advance:
                    target.generation += 1
                target.save(using=self.using)
            if advance:
                OcrApplication.objects.using(self.using).filter(
                    target_id__in=roots,
                    state__in=["waiting", "ready", "outcome_unknown"],
                ).update(state="superseded", updated_at=timezone.now())
            OcrMutation.objects.using(self.using).create(
                token=token,
                roots=roots,
                generations={str(t.pk): t.generation for t in targets},
                kind=kind,
                evidence={"process": process_identity()},
            )
        return token

    def finish_mutation(self, token, *, success, evidence=None):
        if not success:
            return self.interrupted(
                token,
                reason=(evidence or {}).get("reason", "UNKNOWN_EFFECTS"),
            )
        mutation = OcrMutation.objects.using(self.using).get(pk=token)
        if mutation.state == "complete":
            return
        with transaction.atomic(using=self.using):
            targets = self._targets(mutation.roots)
            mutation = (
                OcrMutation.objects.using(self.using).select_for_update().get(pk=token)
            )
            self._owned(targets, mutation)
            if (
                OcrApplication.objects.using(self.using)
                .filter(mutation=mutation)
                .exists()
            ):
                raise CoordinationConflict("G1_APPLICATION_COMPLETION_REQUIRED")
            self._complete(targets, mutation, evidence or {})

    def _owned(self, targets, mutation):
        if mutation.state != "owned" or any(
            t.owner_token != mutation.pk
            or t.generation != mutation.generations.get(str(t.pk))
            for t in targets
        ):
            raise CoordinationConflict("G1_OWNER_MISMATCH")

    def _complete(self, targets, mutation, evidence):
        from documents.models import Document

        for target in targets:
            target.owner_token = None
            target.phase = "idle"
            target.deleted = (
                not Document.objects.using(self.using).filter(pk=target.pk).exists()
            )
            target.save(using=self.using)
        mutation.state = "complete"
        mutation.ended_at = timezone.now()
        mutation.evidence = {**mutation.evidence, **evidence}
        mutation.save(using=self.using)

    def _document(self, document_id, *, media_types=None):
        from documents.models import Document

        document = Document.objects.using(self.using).filter(pk=document_id).first()
        if (
            document is None
            or document.root_document_id is not None
            or document.version_index is not None
            or Document.global_objects.using(self.using)
            .filter(root_document_id=document_id)
            .exists()
            or document.mime_type not in (media_types or {"application/pdf"})
        ):
            raise CoordinationConflict("G1_INELIGIBLE_ROOT")
        return document

    def _eligible(self, document_id, user_id, *, media_types=None):
        from documents.permissions import permitted_document_ids

        document = self._document(document_id, media_types=media_types)
        user = User.objects.using(self.using).filter(pk=user_id, is_active=True).first()
        if (
            user is None
            or not user.has_perm("documents.change_document")
            or not permitted_document_ids(user, perm="change_document")
            .filter(pk=document.pk)
            .exists()
        ):
            raise CoordinationConflict("G1_AUTHORIZATION_DENIED")
        return document

    def register_application(
        self,
        intent,
        *,
        user_id,
        origin_reference,
        route_revision,
        snapshot_token=None,
        admission_evidence=None,
    ):
        from documents import ocr_general

        context = intent["context"]
        if context["purpose"] != "authoritative" or not route_revision:
            raise CoordinationConflict("G1_AUTHORITATIVE_REQUIRED")
        document_id = int(context["document_id"])
        media_types = ocr_general.media_types_for_intent(intent, route_revision)
        raw = json.dumps(intent, sort_keys=True, separators=(",", ":"), allow_nan=False)
        existing = (
            OcrApplication.objects.using(self.using)
            .filter(pk=context["request_id"])
            .first()
        )
        if existing is not None:
            with transaction.atomic(using=self.using):
                self._targets([existing.target_id])
                existing = (
                    OcrApplication.objects.using(self.using)
                    .select_for_update()
                    .get(pk=existing.pk)
                )
                if (
                    existing.attempt.request_body != raw
                    or existing.attempt.route_revision != route_revision
                    or existing.initiator_pk != user_id
                    or existing.origin_reference != origin_reference
                ):
                    raise CoordinationConflict("G1_INTENT_CONFLICT")
                return existing
        if snapshot_token is None:
            self._eligible(document_id, user_id, media_types=media_types)
        token = snapshot_token or self._begin(
            [document_id],
            kind="snapshot",
            advance=False,
            admission=True,
        )
        try:
            document = self._eligible(document_id, user_id, media_types=media_types)
            digest = source_digest(document.source_path)
            if digest != intent["input"]["digest"]:
                raise CoordinationConflict("G1_SOURCE_CHANGED")
            with transaction.atomic(using=self.using):
                targets = self._targets([document_id])
                target = targets[0]
                mutation = (
                    OcrMutation.objects.using(self.using)
                    .select_for_update()
                    .get(pk=token)
                )
                self._owned(targets, mutation)
                self._eligible(document_id, user_id, media_types=media_types)
                if target.admission_frozen or target.deleted:
                    raise CoordinationConflict("G1_ADMISSION_FROZEN")
                generation = target.generation + 1
                if (
                    generation > MAXIMUM_GENERATION
                    or context["attempt_generation"] != generation
                ):
                    raise CoordinationConflict("G1_GENERATION_MISMATCH")
                attempt = OcrDeliveryAttempt.objects.using(self.using).create(
                    request_id=UUID(context["request_id"]),
                    request_event_id=UUID(context["event_id"]),
                    generation=generation,
                    correlation_id=UUID(context["correlation_id"]),
                    request_body=raw,
                    request_fingerprint=hashlib.sha256(raw.encode()).hexdigest(),
                    route_revision=route_revision,
                )
                application = OcrApplication.objects.using(self.using).create(
                    attempt=attempt,
                    target=target,
                    generation=generation,
                    selected_pk=document_id,
                    version_string=f"row:{document_id}:index:root",
                    source_sha256=digest,
                    initiator_pk=user_id,
                    origin_reference=origin_reference,
                    evidence=admission_evidence or {},
                )
                OcrApplication.objects.using(self.using).filter(
                    target=target,
                    state__in=["waiting", "outcome_unknown", "ready"],
                ).exclude(pk=application.pk).update(
                    state="superseded",
                    updated_at=timezone.now(),
                )
                target.generation = generation
                target.owner_token = None
                target.phase = "idle"
                target.save(using=self.using)
                mutation.state = "complete"
                mutation.ended_at = timezone.now()
                mutation.evidence = {**mutation.evidence, "snapshot_complete": True}
                mutation.save(using=self.using)
            return application
        except BaseException:
            self.finish_mutation(
                token,
                success=True,
                evidence={"snapshot_no_canonical_effects": True},
            )
            raise

    def ready(self, request_id, receipt_id, evidence):
        application = OcrApplication.objects.using(self.using).get(pk=request_id)
        with transaction.atomic(using=self.using):
            self._targets([application.target_id])
            application = (
                OcrApplication.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            if application.state not in {"waiting", "outcome_unknown", "ready"}:
                raise CoordinationConflict("G1_APPLICATION_CLOSED")
            receipt = OcrDeliveryReceipt.objects.using(self.using).get(pk=receipt_id)
            if (
                receipt.attempt_id != application.pk
                or receipt.disposition != "received"
                or receipt.body_digest != evidence.get("receipt_digest")
                or application.source_sha256 != evidence.get("input_digest")
                or OcrDeliveryReceipt.objects.using(self.using)
                .filter(
                    attempt_id=request_id,
                    disposition="quarantined",
                )
                .exists()
            ):
                raise CoordinationConflict("G1_RECEIPT_BINDING")
            if application.state == "ready" and (
                application.receipt_id != receipt.pk
                or any(application.evidence.get(k) != v for k, v in evidence.items())
            ):
                raise CoordinationConflict("G1_MATERIALIZATION_CONFLICT")
            application.receipt = receipt
            application.evidence = {**application.evidence, **evidence}
            application.state = "ready"
            application.updated_at = timezone.now()
            application.save(using=self.using)
            return application

    def claim(self, request_id):
        application = OcrApplication.objects.using(self.using).get(pk=request_id)
        rejection = None
        with transaction.atomic(using=self.using):
            targets = self._targets([application.target_id])
            target = targets[0]
            attempt = (
                OcrDeliveryAttempt.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            application = (
                OcrApplication.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            if application.state != "ready" or target.owner_token is not None:
                raise CoordinationConflict("G1_APPLICATION_NOT_READY")
            receipt = (
                OcrDeliveryReceipt.objects.using(self.using)
                .filter(
                    pk=application.receipt_id,
                    attempt_id=request_id,
                    disposition="received",
                )
                .first()
            )
            if (
                application.selected_pk != target.pk
                or application.version_string != f"row:{target.pk}:index:root"
                or application.generation != attempt.generation
                or hashlib.sha256(attempt.request_body.encode()).hexdigest()
                != attempt.request_fingerprint
                or receipt is None
                or receipt.body is None
                or hashlib.sha256(receipt.body.encode()).hexdigest()
                != receipt.body_digest
                or application.evidence.get("receipt_digest") != receipt.body_digest
            ):
                raise CoordinationConflict("G1_APPLICATION_BINDING")
            if target.generation != application.generation or target.deleted:
                rejection = "G1_SUPERSEDED"
            else:
                try:
                    from documents import ocr_general

                    self._eligible(
                        application.selected_pk,
                        application.initiator_pk,
                        media_types=ocr_general.media_types_for_attempt(attempt),
                    )
                except CoordinationConflict as error:
                    rejection = str(error)
            if rejection:
                application.state = (
                    "authorization_denied"
                    if rejection == "G1_AUTHORIZATION_DENIED"
                    else "superseded"
                )
                application.updated_at = timezone.now()
                application.save(using=self.using)
            else:
                token = uuid4()
                OcrMutation.objects.using(self.using).create(
                    token=token,
                    roots=[target.pk],
                    generations={str(target.pk): target.generation},
                    kind="remote-reprocess",
                    evidence={
                        "process": process_identity(),
                        "application_protocol": APPLICATION_PROTOCOL,
                        "application_phase": "claimed",
                    },
                )
                target.owner_token = token
                target.phase = "applying"
                target.save(using=self.using)
                application.state = "applying"
                application.mutation_id = token
                application.updated_at = timezone.now()
                application.save(using=self.using)
        if rejection:
            raise CoordinationConflict(rejection)
        try:
            document = self._document(
                application.selected_pk,
                media_types=ocr_general.media_types_for_attempt(attempt),
            )
            if source_digest(document.source_path) != application.source_sha256:
                raise CoordinationConflict("G1_SOURCE_CHANGED")
        except CoordinationConflict:
            with transaction.atomic(using=self.using):
                targets = self._targets([application.target_id])
                mutation = (
                    OcrMutation.objects.using(self.using)
                    .select_for_update()
                    .get(pk=token)
                )
                self._owned(targets, mutation)
                application.state = "superseded"
                application.save(using=self.using)
                self._complete(targets, mutation, {"pre_effect_source_rejected": True})
            raise
        except BaseException:
            self.interrupted(token, reason="SOURCE_REVALIDATION_UNCERTAIN")
            raise
        return token

    def reject_before_claim(self, request_id, *, reason):
        application = OcrApplication.objects.using(self.using).get(pk=request_id)
        with transaction.atomic(using=self.using):
            self._targets([application.target_id])
            application = (
                OcrApplication.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            if (
                application.state not in {"waiting", "outcome_unknown", "ready"}
                or application.mutation_id is not None
            ):
                raise CoordinationConflict("G1_APPLICATION_CLOSED")
            application.state = "superseded"
            application.evidence = {
                **application.evidence,
                "pre_application_rejection": reason,
            }
            application.save(using=self.using, update_fields=["state", "evidence"])

    def applied(self, request_id, token, evidence):
        application = OcrApplication.objects.using(self.using).get(pk=request_id)
        with transaction.atomic(using=self.using):
            targets = self._targets([application.target_id])
            application = (
                OcrApplication.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            mutation = (
                OcrMutation.objects.using(self.using)
                .select_for_update()
                .filter(pk=token)
                .first()
            )
            if mutation is None:
                raise CoordinationConflict("G1_OWNER_MISMATCH")
            self._owned(targets, mutation)
            if (
                application.mutation_id != token
                or application.state != "applying"
                or evidence.get("continuation_finished") is not True
                or evidence.get("parser_cleanup_finished") is not True
                or mutation.evidence.get("application_phase") != "continuation_complete"
                or mutation.evidence.get("continuation_evidence") != evidence
            ):
                raise CoordinationConflict("G1_COMPLETION_EVIDENCE_REQUIRED")
            application.state = "applied"
            application.evidence = {**application.evidence, "completion": evidence}
            application.updated_at = timezone.now()
            application.save(using=self.using)
            self._complete(targets, mutation, evidence)

    def application_checkpoint(self, request_id, token, phase, evidence=None):
        application = OcrApplication.objects.using(self.using).get(pk=request_id)
        with transaction.atomic(using=self.using):
            targets = self._targets([application.target_id])
            OcrDeliveryAttempt.objects.using(self.using).select_for_update().get(
                pk=request_id,
            )
            application = (
                OcrApplication.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            mutation = (
                OcrMutation.objects.using(self.using).select_for_update().get(pk=token)
            )
            self._owned(targets, mutation)
            expected = {
                "effects_started": "claimed",
                "continuation_complete": "effects_started",
            }
            if (
                application.state != "applying"
                or application.mutation_id != token
                or mutation.evidence.get("application_protocol") != APPLICATION_PROTOCOL
                or mutation.evidence.get("application_phase") != expected.get(phase)
                or phase not in expected
            ):
                raise CoordinationConflict("G1_APPLICATION_CHECKPOINT")
            if phase == "continuation_complete" and (
                not evidence
                or evidence.get("continuation_finished") is not True
                or evidence.get("parser_cleanup_finished") is not True
            ):
                raise CoordinationConflict("G1_COMPLETION_EVIDENCE_REQUIRED")
            mutation.evidence = {**mutation.evidence, "application_phase": phase}
            if evidence is not None:
                mutation.evidence["continuation_evidence"] = evidence
            mutation.save(using=self.using, update_fields=["evidence"])

    def interrupted(self, token, *, reason):
        mutation = OcrMutation.objects.using(self.using).get(pk=token)
        with transaction.atomic(using=self.using):
            targets = self._targets(mutation.roots)
            mutation = (
                OcrMutation.objects.using(self.using).select_for_update().get(pk=token)
            )
            if mutation.state in {"recovery_required", "complete"}:
                return
            self._owned(targets, mutation)
            for target in targets:
                target.phase = "recovery_required"
                target.save(using=self.using)
            mutation.state = "recovery_required"
            mutation.evidence = {**mutation.evidence, "reason": reason}
            mutation.save(using=self.using)
            OcrApplication.objects.using(self.using).filter(mutation=mutation).update(
                state="recovery_required",
                updated_at=timezone.now(),
            )

    def inspect(self, root_pk):
        target = OcrMutationTarget.objects.using(self.using).get(pk=root_pk)
        return {
            "root_pk": target.pk,
            "generation": target.generation,
            "owner_token": str(target.owner_token) if target.owner_token else None,
            "phase": target.phase,
            "deleted": target.deleted,
            "admission_frozen": target.admission_frozen,
        }

    def assert_owner(self, token, document_ids):
        mutation = OcrMutation.objects.using(self.using).get(pk=token)
        if not set(self._roots(document_ids)).issubset(mutation.roots):
            raise CoordinationConflict("G1_ROOT_SET_EXPANSION")
        targets = list(
            OcrMutationTarget.objects.using(self.using).filter(pk__in=mutation.roots),
        )
        if len(targets) != len(mutation.roots):
            raise CoordinationConflict("G1_OWNER_MISMATCH")
        self._owned(targets, mutation)


def source_digest(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def process_identity():
    return {
        "host": socket.gethostname(),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "pid": os.getpid(),
        "start": Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19],
        "pid_namespace": str(Path("/proc/self/ns/pid").readlink()),
    }


@dataclass
class MutationScope:
    token: object
    failed: bool = False
    completed: bool = False
    completion_evidence: dict | None = None


def coordination_enabled():
    return getattr(settings, "OCR_G1_ENABLED", False)


@contextmanager
def mutation_scope(document_ids, *, kind, explicit=False, token=None):
    if not coordination_enabled():
        yield None
        return
    store = CoordinationStore()
    current = _current.get()
    if current is not None:
        store.assert_owner(current.token, document_ids)
        yield current
        return
    scope = MutationScope(token or store.begin_mutation(document_ids, kind=kind))
    state = _current.set(scope)
    try:
        yield scope
        if scope.failed or (explicit and not scope.completed):
            store.interrupted(scope.token, reason="CONTINUATION_UNCERTAIN")
        elif token is None:
            store.finish_mutation(scope.token, success=True)
    except BaseException:
        store.interrupted(scope.token, reason="MUTATION_INTERRUPTED")
        raise
    finally:
        _current.reset(state)


def mutation_failed():
    current = _current.get()
    if current is not None:
        current.failed = True


def mutation_completed():
    current = _current.get()
    if current is not None:
        current.completed = True


def assert_current_owner(document_ids):
    current = _current.get()
    if current is not None:
        CoordinationStore().assert_owner(current.token, document_ids)
