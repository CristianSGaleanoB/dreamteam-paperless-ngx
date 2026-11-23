import json
import time
from pathlib import Path

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.ocr_g5_connector import G5ReceiptStore
from documents.ocr_g5_connector import configured_connector


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--intent", type=Path, required=True)
        parser.add_argument("--catalog", type=Path, required=True)
        parser.add_argument("--wait-seconds", type=int, default=180)

    def handle(self, *args, **options):
        if not 1 <= options["wait_seconds"] <= 180:
            raise CommandError("CONNECTOR_WAIT_BOUND")
        store = G5ReceiptStore(options["catalog"])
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
                self.stdout.write("G5 durable receipt committed and acknowledged")
                return
            time.sleep(0.1)
        raise CommandError("G5_RECEIPT_PENDING_RETAIN_ARTIFACTS")
