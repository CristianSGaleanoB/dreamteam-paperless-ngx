from functools import wraps

from django.conf import settings
from django.db import router
from django.db import transaction


def document_transaction(method):
    """Include model signals and soft-delete cascades in the same capture unit."""

    @wraps(method)
    def wrapped(instance, *args, **kwargs):
        if not settings.SEARCH_PROJECTION_ENABLED:
            return method(instance, *args, **kwargs)
        using = kwargs.get("using") or router.db_for_write(
            type(instance),
            instance=instance,
        )
        with transaction.atomic(using=using):
            return method(instance, *args, **kwargs)

    return wrapped
