from django.db import transaction


class CaptureWrite:
    def execute_sql(self, *args, **kwargs):
        from documents.search_projection.lifecycle import capture_write
        from documents.search_projection.lifecycle import tracks

        if not tracks(self.query):
            return super().execute_sql(*args, **kwargs)
        with transaction.atomic(using=self.using, savepoint=False):
            return capture_write(self, super().execute_sql, args, kwargs)
