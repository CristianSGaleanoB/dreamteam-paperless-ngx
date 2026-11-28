"""Retained isolated Python outcome consumer for synthetic transport qualification.

It records or quarantines durable receipts before ACK. Active processing instead
uses the C# connector; this module is preserved for compatibility and evidence.
"""

import logging
from datetime import UTC
from datetime import datetime

from django.db import transaction

from documents.ocr_delivery_models import ReceiptDisposition
from documents.ocr_event_trust import SERVICE_PRINCIPAL
from documents.ocr_event_trust import TrustError

logger = logging.getLogger("paperless.ocr_event_bridge")


class OutcomeConsumer:
    """Retained isolated synthetic receipt-before-ACK consumer, separate from active C# processing."""

    def __init__(self, store, streams, options, *, verifier=None, clock=None):
        """With ``verifier`` (G3, default off) an outcome must carry a valid signature from
        the OCR service principal before I3 may record it; failures get a payload-free
        quarantine receipt with the trust code. A valid signature never bypasses I3
        binding, stale-generation or conflict checks.

        Args:
            store: Django-owned durable intent/receipt or canonical coordination store.
            options: Existing validated runtime/command options without changing defaults.
            verifier: Optional pinned expected-service event verifier.
            clock: Injected current time source; does not reset retained deadlines.
            streams: Retained isolated stream transport with explicit read, quarantine and ACK operations.
        """
        self.store = store
        self.streams = streams
        self.options = options
        self.verifier = verifier
        self.clock = clock or (lambda: datetime.now(UTC))

    def run_once(self):
        """Read a bounded batch, verify/classify, commit received/quarantine receipts and then ACK entries."""
        if transaction.get_connection(self.store.using).in_atomic_block:
            raise ValueError("BRIDGE_TRANSACTION")
        deliveries = self.streams.read()
        for delivery in deliveries:
            source = {
                "stream": self.options.outcome_stream,
                "group": self.options.group,
                "entry_id": delivery.entry_id,
            }
            rejected = self._untrusted(delivery)
            if delivery.delivery_count > self.options.maximum_deliveries or rejected:
                receipt = self.store.quarantine_receipt(
                    delivery.body,
                    reason=rejected or "DELIVERY_EXHAUSTED",
                    **source,
                )
            else:
                receipt = self.store.record_receipt(delivery.body, **source)
            if receipt.disposition == ReceiptDisposition.QUARANTINED:
                self.streams.quarantine(delivery, receipt.reason)
            self.streams.ack(delivery.entry_id)
            logger.info("Synthetic OCR receipt %s", receipt.disposition)
        return len(deliveries)

    def _untrusted(self, delivery):
        """Return the safe expected-service origin rejection code, or None for verified/disabled trust.

        Args:
            delivery: Observed broker outcome entry to verify or quarantine.
        """
        if self.verifier is None:
            return None
        try:
            self.verifier.verify(
                delivery.body,
                delivery.trust,
                now=self.clock(),
                expected_principal=SERVICE_PRINCIPAL,
            )
        except TrustError as error:
            return error.code
        return None
