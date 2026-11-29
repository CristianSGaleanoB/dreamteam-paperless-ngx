from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.search_projection.reconciliation import reconcile


class Command(BaseCommand):
    help = "Record Search events for pre-existing or missed document changes"

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=200)

    def handle(self, *args, **options):
        try:
            result = reconcile(options["batch_size"])
        except (RuntimeError, ValueError) as error:
            raise CommandError(str(error)) from None
        summary = (
            f"recorded={result.recorded} deleted={result.deleted} "
            f"unchanged={result.unchanged} failed={len(result.failed)}"
        )
        if result.failed:
            roots = ", ".join(f"{pk} ({kind})" for pk, kind in result.failed.items())
            raise CommandError(f"{summary}; roots not recorded: {roots}")
        return summary
