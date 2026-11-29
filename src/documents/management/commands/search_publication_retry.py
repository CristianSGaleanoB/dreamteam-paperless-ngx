import logging
from uuid import UUID

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.search_projection.delivery import recover


class Command(BaseCommand):
    help = "Restore the automatic attempt budget for one blocked Search event"

    def add_arguments(self, parser):
        parser.add_argument("--event-id", type=UUID, required=True)

    def handle(self, *args, **options):
        event_id = options["event_id"]
        if not recover(event_id):
            raise CommandError("Event has no blocked delivery")
        logging.getLogger(__name__).info(
            "Search delivery requeued event_id=%s",
            event_id,
        )
        return "Delivery requeued"
