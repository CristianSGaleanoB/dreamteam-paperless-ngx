"""I4 lease subset of the proposed OCR reconciliation command (inspect/release/sweep).

Sweeping always consults the I3 receipt journal; control files alone never delete bytes.

I7 extends this command with application recovery. Releasing another holder's hold is
an operator recovery action: run it only after that worker is confirmed stopped.
"""

import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.db import transaction

from documents.ocr_application_recovery import reconcile_application
from documents.ocr_application_recovery import resume_admission
from documents.ocr_application_waiters import authorize_pre_application_retry
from documents.ocr_artifact_journal import JournalGuard
from documents.ocr_artifacts import ArtifactError
from documents.ocr_artifacts import ArtifactVolume
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_intake import require_default_database
from documents.ocr_intake_continuation import recovery_disposition
from documents.ocr_intake_recovery import reconcile_intake


class Command(BaseCommand):
    """Inspect or explicitly reconcile OCR artifact, existing-document and intake obligations using durable proof."""

    help = "Inspect, release or sweep OCR artifact namespaces on the shared volume."

    def add_arguments(self, parser):
        """Declare the existing command's bounded identity, evidence and operation arguments.

        Args:
            parser: Original parser or workspace facade borrowed by canonical continuation.
        """
        actions = parser.add_subparsers(dest="action", required=True)
        inspect = actions.add_parser("inspect")
        inspect.add_argument("request_id")
        release = actions.add_parser("release")
        release.add_argument("request_id")
        release.add_argument("holder_id")
        sweep = actions.add_parser("sweep")
        sweep.add_argument("--grace-seconds", type=int, required=True)
        for action in (inspect, release, sweep):
            action.add_argument("--root", required=True)
        application_inspect = actions.add_parser("application-inspect")
        application_inspect.add_argument("root_pk", type=int)
        application_freeze = actions.add_parser("application-freeze")
        application_freeze.add_argument("root_pk", type=int)
        application_hold = actions.add_parser("application-hold")
        application_hold.add_argument("owner_token", type=UUID)
        application_retry = actions.add_parser("application-retry")
        application_retry.add_argument("request_id", type=UUID)
        application_resolve = actions.add_parser("application-resolve")
        application_resolve.add_argument("request_id", type=UUID)
        application_resolve.add_argument(
            "--owner-token",
            dest="expected_owner",
            type=UUID,
            required=True,
        )
        application_resolve.add_argument(
            "--disposition",
            choices=["confirm_complete", "abandon_before_effects"],
            required=True,
        )
        application_resume = actions.add_parser("application-unfreeze")
        application_resume.add_argument("root_pk", type=int)
        for action in (application_resolve, application_resume):
            action.add_argument("--operator-user", type=int, required=True)
            action.add_argument("--reference", required=True)
        intake_inspect = actions.add_parser("intake-inspect")
        intake_inspect.add_argument("intake_id", type=UUID)
        intake_resolve = actions.add_parser("intake-resolve")
        intake_resolve.add_argument("intake_id", type=UUID)
        intake_resolve.add_argument("--owner-token", type=UUID, required=True)
        intake_resolve.add_argument("--operator-user", type=int, required=True)
        intake_resolve.add_argument("--reference", required=True)

    def handle(self, *args, **options):
        """Inspect or explicitly reconcile OCR artifact, existing-document and intake obligations using durable proof. Missing or conflicting proof remains a visible command failure.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            options: Existing validated runtime/command options without changing defaults.
        """
        if options["action"].startswith("intake-"):
            try:
                require_default_database()
                if options["action"] == "intake-resolve":
                    result = reconcile_intake(
                        options["intake_id"],
                        options["owner_token"],
                        operator_user_id=options["operator_user"],
                        reference=options["reference"],
                    )
                else:
                    row = OcrIntake.objects.get(pk=options["intake_id"])
                    result = {
                        "intake_id": str(row.pk),
                        "request_id": str(row.request_id),
                        "canonical_pk": row.canonical_pk,
                        "state": row.state,
                        "owner_token": str(row.mutation_id)
                        if row.mutation_id
                        else None,
                        "completion_recorded": bool(row.evidence.get("completion")),
                        "recovery_protocol": row.evidence.get("continuation", {}).get(
                            "protocol",
                        ),
                        "recovery_phase": row.evidence.get("continuation", {}).get(
                            "phase",
                        ),
                        "recovery_epoch": row.evidence.get("continuation", {}).get(
                            "epoch",
                        ),
                        "recovery_disposition": recovery_disposition(row),
                        "automatic_recovery_hold": row.evidence.get(
                            "automatic_recovery_hold",
                        ),
                        "recovery_delivery": row.evidence.get("recovery_delivery"),
                    }
            except CoordinationConflict as error:
                raise CommandError(str(error)) from None
            except (OSError, KeyError, ValueError, OcrIntake.DoesNotExist):
                raise CommandError(
                    "I8_RECOVERY_EVIDENCE_UNAVAILABLE_RETAIN_HOLD",
                ) from None
            self.stdout.write(json.dumps(result, sort_keys=True))
            return
        if options["action"].startswith("application-"):
            store = CoordinationStore()
            if options["action"] in {"application-resolve", "application-unfreeze"}:
                try:
                    operation = {
                        "operator_user_id": options["operator_user"],
                        "reference": options["reference"],
                    }
                    if options["action"] == "application-resolve":
                        result = reconcile_application(
                            options["request_id"],
                            options["expected_owner"],
                            disposition=options["disposition"],
                            **operation,
                        )
                    else:
                        resume_admission(options["root_pk"], **operation)
                        result = store.inspect(options["root_pk"])
                except CoordinationConflict as error:
                    raise CommandError(str(error)) from None
                except (OSError, KeyError, ValueError):
                    raise CommandError(
                        "G1_RECOVERY_EVIDENCE_UNAVAILABLE_RETAIN_HOLD",
                    ) from None
                self.stdout.write(json.dumps(result, sort_keys=True))
                return
            if options["action"] == "application-retry":
                authorize_pre_application_retry(options["request_id"])
                self.stdout.write(
                    json.dumps(
                        {
                            "request_id": str(options["request_id"]),
                            "retry_authorized": True,
                        },
                    ),
                )
                return
            if options["action"] == "application-hold":
                store.interrupted(
                    options["owner_token"],
                    reason="OPERATOR_INTERRUPTION_HOLD",
                )
                self.stdout.write(
                    json.dumps(
                        {
                            "owner_token": str(options["owner_token"]),
                            "hold_recorded": True,
                        },
                    ),
                )
                return
            if options["action"] == "application-freeze":
                with transaction.atomic():
                    target = store._targets([options["root_pk"]])[0]
                    target.admission_frozen = True
                    target.save(update_fields=["admission_frozen"])
            result = store.inspect(options["root_pk"])
            result["applications"] = [
                {
                    "request_id": str(app.pk),
                    "generation": app.generation,
                    "state": app.state,
                    "application_phase": app.mutation.evidence.get("application_phase")
                    if app.mutation_id
                    else None,
                    "application_protocol": app.mutation.evidence.get(
                        "application_protocol",
                    )
                    if app.mutation_id
                    else None,
                    "owner_process": app.mutation.evidence.get("process")
                    if app.mutation_id
                    else None,
                }
                for app in OcrApplication.objects.select_related("mutation").filter(
                    target_id=options["root_pk"],
                )
            ]
            self.stdout.write(json.dumps(result, sort_keys=True))
            return
        try:
            volume = ArtifactVolume(options["root"])
            guard = JournalGuard()
            if options["action"] == "inspect":
                result = volume.inspect(options["request_id"])
                try:
                    result["journal"] = guard.state(options["request_id"])
                except DatabaseError:
                    result["journal"] = "unavailable"
            elif options["action"] == "release":
                application = OcrApplication.objects.filter(
                    pk=options["request_id"],
                ).first()
                hold = volume.inspect(options["request_id"])["holds"].get(
                    options["holder_id"],
                    {},
                )
                if (
                    application is not None
                    and hold.get("role") == "acl_obligation"
                    and guard.state(options["request_id"]) != "terminal"
                ):
                    raise CommandError("I7_APPLICATION_OBLIGATION_RETAINED")
                volume.release_hold(options["request_id"], options["holder_id"])
                result = volume.inspect(options["request_id"])
            else:
                if options["grace_seconds"] < 0:
                    raise CommandError("grace must not be negative")
                result = [
                    {
                        "request_id": r.request_id,
                        "outcome": r.outcome,
                        "reason": r.reason,
                    }
                    for r in volume.sweep(
                        now=datetime.now(UTC),
                        grace=timedelta(seconds=options["grace_seconds"]),
                        guard=guard,
                    )
                ]
        except ArtifactError as error:
            raise CommandError(error.code) from None
        self.stdout.write(json.dumps(result, sort_keys=True))
