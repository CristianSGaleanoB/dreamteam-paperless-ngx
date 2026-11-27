"""Retained isolated Python outcome consumer for synthetic transport qualification.

It records or quarantines durable receipts before ACK. Active processing instead
uses the C# connector; this module is preserved for compatibility and evidence.
"""

import time
from uuid import UUID

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.ocr_bridge_settings import BridgeSettings
from documents.ocr_delivery import DeliveryStore
from documents.ocr_event_bridge import OutcomeConsumer
from documents.ocr_event_trust import TrustSettings
from documents.ocr_publication import OcrPublisher
from documents.ocr_publication import PublicationPolicy
from documents.ocr_transport import ValkeyTransport


class Command(BaseCommand):
    """Run the retained explicitly isolated synthetic Python publisher/receipt bridge."""

    def add_arguments(self, parser):
        """Declare one-iteration and optional stable request selection for the isolated bridge.

        Args:
            parser: Original parser or workspace facade borrowed by canonical continuation.
        """
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--request-id", type=UUID)

    def handle(self, *args, **options):
        """Compose explicit synthetic transport/trust policy and repeat bounded publication/receipt-before-ACK cycles.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            options: Existing validated runtime/command options without changing defaults.
        """
        try:
            settings = BridgeSettings.from_environment()
            if settings is None:
                self.stdout.write("OCR_BRIDGE_DISABLED")
                return
            store = DeliveryStore(settings.catalog)
            # G3 (default off): sign requests at publication, verify outcomes before receipt.
            trust = TrustSettings.from_environment()
            streams = ValkeyTransport(
                settings,
                signer=trust.signer() if trust else None,
                admission_window=trust.admission_window if trust else None,
            )
            publisher = OcrPublisher(
                store,
                streams,
                PublicationPolicy.from_environment(),
            )
            consumer = OutcomeConsumer(
                store,
                streams,
                settings,
                verifier=trust.verifier() if trust else None,
            )
            while True:
                if options["request_id"] is not None:
                    publisher.publish(options["request_id"])
                else:
                    publisher.resume(limit=settings.batch_size)
                consumer.run_once()
                if options["once"]:
                    return
                time.sleep(settings.poll_seconds)
        except KeyboardInterrupt:
            return
        except Exception as error:
            raise CommandError("OCR_BRIDGE_STOPPED_" + type(error).__name__) from None
