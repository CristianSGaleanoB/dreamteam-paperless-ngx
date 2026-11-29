from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.search_projection import barrier


class Command(BaseCommand):
    help = "Pause or resume Search publication around an index reconstruction"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["engage", "release", "status"])

    def handle(self, *args, **options):
        if options["action"] == "engage":
            try:
                barrier.engage()
            except barrier.BarrierEngaged as error:
                raise CommandError(str(error)) from None
        elif options["action"] == "release":
            barrier.release()
        engaged = barrier.current()
        return f"engaged boundary={engaged.boundary}" if engaged else "released"
