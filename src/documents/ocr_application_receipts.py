import hashlib
import json

from django.db import transaction

from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_g5_connector import G5ReceiptStore


class G5ApplicationStore(G5ReceiptStore):
    def register_intent(self, intent, *, route_revision):
        raise DeliveryConflict("I7_AUTHORIZED_ADMISSION_REQUIRED")

    def _check_intent(self, attempt):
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
