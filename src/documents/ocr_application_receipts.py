"""Bind authoritative existing-document receipts to Django application coordination.

Generic receipt registration cannot admit authoritative work. Candidate receipts
are committed under target/application locks, and conflicts retain quarantine or
recovery state rather than silently acknowledging or applying different output.
"""

import hashlib
import json

from django.db import transaction

from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_event_connector import OcrReceiptStore


class OcrApplicationStore(OcrReceiptStore):
    """Bind authoritative receipts to the already authorized existing-document application."""

    def register_intent(self, intent, *, route_revision):
        """Reject generic authoritative admission; CoordinationStore must register the application.

        Args:
            intent: Saved Django-owned request context, options and original input descriptor.
            route_revision: Saved route revision identifying the accepted integration semantics.
        """
        raise DeliveryConflict("I7_AUTHORIZED_ADMISSION_REQUIRED")

    def _check_intent(self, attempt):
        """Require the saved authoritative request, document and generation to match its application row.

        Args:
            attempt: Durable immutable request and publication state.
        """
        if (
            hashlib.sha256(attempt.request_body.encode()).hexdigest()
            != attempt.request_fingerprint
        ):
            raise DeliveryConflict("INTENT_CORRUPT")
        context = json.loads(attempt.request_body)["context"]
        application = OcrApplication.objects.using(self.using).get(pk=attempt.pk)
        if (
            context["purpose"] != "authoritative"
            or context["request_id"] != str(attempt.pk)
            or context["document_id"] != str(application.selected_pk)
            or context["attempt_generation"] != application.generation
            or attempt.generation != application.generation
        ):
            raise DeliveryConflict("INTENT_CORRUPT")

    def commit_candidate(self, attempt, candidate):
        """Lock target/application state before receipt commit and retain conflicts as quarantine or recovery incidents.

        Args:
            attempt: Durable immutable request and publication state.
            candidate: Checked ACL delivery observation and ephemeral confirmation evidence.
        """
        store = CoordinationStore(using=self.using)
        application = OcrApplication.objects.using(self.using).get(pk=attempt.pk)
        conflict = None
        receipt = None
        with transaction.atomic(using=self.using):
            store._targets([application.target_id])
            application = (
                OcrApplication.objects.using(self.using)
                .select_for_update()
                .get(pk=attempt.pk)
            )
            self._check_intent(attempt)
            try:
                with transaction.atomic(using=self.using):
                    receipt = super().commit_candidate(attempt, candidate)
            except DeliveryConflict as error:
                conflict = error
            if conflict is not None or candidate["disposition"] == "quarantined":
                application.evidence = {
                    **application.evidence,
                    "receipt_incident": True,
                }
                application.save(using=self.using, update_fields=["evidence"])
                if application.state in {"applying", "recovery_required"}:
                    store.interrupted(
                        application.mutation_id,
                        reason="RECEIPT_CONFLICT",
                    )
                elif application.state != "applied":
                    application.state = "quarantined"
                    application.save(using=self.using, update_fields=["state"])
        if conflict is not None:
            raise conflict
        return receipt
