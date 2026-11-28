"""Dispatch and confirm a compare-purpose intent through the active C# connector without canonical application."""

import json
import time
from pathlib import Path

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.ocr_event_connector import OcrReceiptStore
from documents.ocr_event_connector import configured_connector


class Command(BaseCommand):
    """Dispatch and confirm a compare-purpose intent through the active C# connector without canonical application."""

    def add_arguments(self, parser):
        """Declare the existing command's bounded identity, evidence and operation arguments.

        Args:
            parser: Original parser or workspace facade borrowed by canonical continuation.
        """
        parser.add_argument("--intent", type=Path, required=True)
        parser.add_argument("--catalog", type=Path, required=True)
        parser.add_argument("--wait-seconds", type=int, default=180)

    def handle(self, *args, **options):
        """Dispatch and confirm a compare-purpose intent through the active C# connector without canonical application. Missing or conflicting proof remains a visible command failure.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            options: Existing validated runtime/command options without changing defaults.
        """
        if not 1 <= options["wait_seconds"] <= 180:
            raise CommandError("CONNECTOR_WAIT_BOUND")
        store = OcrReceiptStore(options["catalog"])
        connector = configured_connector(store)
        if connector is None:
            raise CommandError("CONNECTOR_DISABLED")
        attempt = store.register_intent(
            json.loads(options["intent"].read_text()),
            route_revision="g5-connector-v1",
        )
        for _ in range(3):
            status = connector.dispatch(attempt.pk)
            if status in {"confirmed", "held", "rejected"}:
                break
            time.sleep(0.1)
        until = time.monotonic() + options["wait_seconds"]
        while time.monotonic() < until:
            if connector.receive(attempt.pk) == "acknowledged":
                self.stdout.write("OCR durable receipt committed and acknowledged")
                return
            time.sleep(0.1)
        raise CommandError("G5_RECEIPT_PENDING_RETAIN_ARTIFACTS")
