import json

from django.core.management.base import BaseCommand

from documents.search_projection.delivery import status


class Command(BaseCommand):
    help = "Report local Search outbox delivery health"

    def handle(self, *args, **options):
        return json.dumps(status(), sort_keys=True)
