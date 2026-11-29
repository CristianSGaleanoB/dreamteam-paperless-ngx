from pathlib import Path

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.search_projection import snapshot


class Command(BaseCommand):
    help = "Reconcile, then export a signed Search reconstruction snapshot"

    def add_arguments(self, parser):
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--key-file", type=Path, required=True)
        parser.add_argument("--batch-size", type=int, default=200)

    def handle(self, *args, **options):
        try:
            result = snapshot.reconcile_and_export(
                Path(options["output"]),
                snapshot.read_key(Path(options["key_file"])),
                options["batch_size"],
            )
        except (snapshot.SnapshotError, RuntimeError, ValueError) as error:
            raise CommandError(str(error)) from None
        return (
            f"boundary={result.boundary}\nroots={result.roots}\n"
            f"sha256={result.digest}\nsignature={result.signature}"
        )
