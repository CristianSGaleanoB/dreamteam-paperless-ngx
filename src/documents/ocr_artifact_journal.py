"""Couples I4 artifact cleanup to the Django-owned durable receipt/application journal.

G2 step 1: recovery checks the journal by request ID before closing (staged orphans are kept).
G2 step 2: the service exchange ends only at the terminal receipt.
G2 step 7: journal/control disagreement or journal loss retains bytes and never authorizes
sweeping. I7 additionally requires a terminal application disposition and completed
receipt confirmation; active or uncertain application ownership retains artifacts.

Receipt-only attempts require a single ``RECEIVED`` receipt before cleanup.
I3 already binds it to the attempt (causation, generation, profile, options) and quarantines
stale, conflicting and duplicate-but-different outcomes, so those can never authorize cleanup.
"""

import logging

from django.db import DatabaseError

from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_delivery import _digest
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_delivery_models import ReceiptDisposition

logger = logging.getLogger("paperless.ocr_artifacts")

_RETAIN = {
    "missing": "JOURNAL_MISSING",
    "in_flight": "JOURNAL_NOT_TERMINAL",
    "corrupt": "JOURNAL_CORRUPT",
}


class JournalGuard:
    """Sweep guard: returns a retention reason, or ``None`` when the journal is terminal."""

    def __init__(self, *, using="default"):
        """Bind artifact retention queries to the selected Django database alias.

        Args:
            using: Django database alias shared by the related coordination transactions.
        """
        self.using = using

    def _attempt(self, request_id):
        """Read a retained request by identity without creating delivery state.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        return (
            OcrDeliveryAttempt.objects.using(self.using).filter(pk=request_id).first()
        )

    def state(self, request_id) -> str:
        """Require intact intent and terminal receipt/application evidence before declaring namespace cleanup safe.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        attempt = self._attempt(request_id)
        if attempt is None:
            return "missing"
        if _digest(attempt.request_body) != attempt.request_fingerprint:
            return "corrupt"
        intake = OcrIntake.objects.using(self.using).filter(attempt=attempt).first()
        if intake is not None:
            if intake.evidence.get("receipt_incident"):
                return "corrupt"
            if intake.state != "applied" or not intake.evidence.get(
                "receipt_confirmation",
            ):
                return "in_flight"
        application = (
            OcrApplication.objects.using(self.using).filter(pk=request_id).first()
        )
        if application is not None:
            if application.evidence.get("receipt_incident"):
                return "corrupt"
            if (
                application.state != "applied"
                and application.evidence.get("waiter", {}).get("phase") == "active"
            ):
                return "in_flight"
            if application.evidence.get(
                "runtime_admission",
            ) and not application.evidence.get("receipt_confirmation"):
                return "in_flight"
            if application.state not in {
                "applied",
                "superseded",
                "authorization_denied",
            }:
                return "in_flight"
        terminal = (
            OcrDeliveryReceipt.objects.using(self.using)
            .filter(attempt=attempt, disposition=ReceiptDisposition.RECEIVED)
            .exists()
        )
        return "terminal" if terminal else "in_flight"

    def __call__(self, request_id) -> str | None:
        """Return a retention code on missing, active, corrupt or unavailable journal evidence.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        try:
            state = self.state(request_id)
        except DatabaseError:
            logger.warning("OCR journal unavailable; artifacts retained")
            return "JOURNAL_UNAVAILABLE"
        return _RETAIN.get(state)
