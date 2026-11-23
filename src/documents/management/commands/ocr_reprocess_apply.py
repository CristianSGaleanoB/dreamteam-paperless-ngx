from uuid import UUID

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination_models import OcrApplication
from documents.tasks import update_document_content_maybe_archive_file


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--request-id", type=UUID, required=True)

    def handle(self, *args, **options):
        application = OcrApplication.objects.get(pk=options["request_id"])
        try:
            update_document_content_maybe_archive_file(
                application.selected_pk,
                ocr_application_id=str(application.pk),
            )
        except CoordinationConflict as error:
            raise CommandError(str(error)) from None
        application.refresh_from_db()
        if application.state != "applied":
            raise CommandError("I7_APPLICATION_NOT_APPLIED_RETAIN_OWNERSHIP")
        self.stdout.write("I7 canonical application is Applied")
