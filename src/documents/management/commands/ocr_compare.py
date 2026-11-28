"""Run a bounded compare-only connector exchange using a held legacy reference and committed receipt."""

import json
import time
from pathlib import Path
from uuid import UUID

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_connector import OcrReceiptStore
from documents.ocr_event_connector import configured_connector


class Command(BaseCommand):
    """Run a bounded compare-only connector exchange using a held legacy reference and committed receipt."""

    def add_arguments(self, parser):
        """Declare the existing command's bounded identity, evidence and operation arguments.

        Args:
            parser: Original parser or workspace facade borrowed by canonical continuation.
        """
        parser.add_argument("--request-id", type=UUID, required=True)
        parser.add_argument("--reference", type=Path, required=True)
        parser.add_argument("--catalog", type=Path, required=True)
        parser.add_argument("--wait-seconds", type=int, default=180)

    def handle(self, *args, **options):
        """Run a bounded compare-only connector exchange using a held legacy reference and committed receipt. Missing or conflicting proof remains a visible command failure.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            options: Existing validated runtime/command options without changing defaults.
        """
        if not 1 <= options["wait_seconds"] <= 180:
            raise CommandError("COMPARISON_WAIT_BOUND")
        store = OcrReceiptStore(options["catalog"])
        connector = configured_connector(store)
        if connector is None or not connector.comparison_enabled:
            raise CommandError("COMPARISON_DISABLED")
        with options["reference"].open("rb") as source:
            raw = source.read(16385)
        if len(raw) > 16384:
            raise CommandError("COMPARISON_REFERENCE_SIZE")
        reference = json.loads(raw)
        request_id = options["request_id"]
        receipts = OcrDeliveryReceipt.objects.using(store.using).filter(
            attempt_id=request_id,
            disposition="received",
        )
        if not receipts.exists():
            connector.dispatch(request_id)
            until = time.monotonic() + options["wait_seconds"]
            while time.monotonic() < until:
                if connector.receive(request_id) == "acknowledged":
                    break
                time.sleep(0.1)
            if not receipts.exists():
                raise CommandError("COMPARISON_RECEIPT_PENDING_RETAIN_ARTIFACTS")
        report = connector.compare(request_id, reference)
        self.stdout.write(json.dumps(report, sort_keys=True))
