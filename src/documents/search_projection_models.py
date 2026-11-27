from django.db import models


class SearchProjectionRoot(models.Model):
    """Stable lock row. The greatest event revision is the ledger head."""

    root_id = models.PositiveBigIntegerField(primary_key=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(root_id__gt=0),
                name="search_root_positive",
            ),
        ]

    def __str__(self):
        return f"Search root {self.pk}"


class _ImmutableEvents(models.QuerySet):
    def bulk_create(self, *args, **kwargs):
        raise TypeError("Insert Search projection events individually")

    def update(self, **kwargs):
        raise TypeError("Search projection events are immutable")

    def delete(self):
        raise TypeError("Search projection events are immutable")


class SearchProjectionEvent(models.Model):
    event_id = models.UUIDField(primary_key=True)
    root = models.ForeignKey(SearchProjectionRoot, on_delete=models.PROTECT)
    revision = models.PositiveBigIntegerField()
    deleted = models.BooleanField()
    envelope = models.BinaryField()

    objects = _ImmutableEvents.as_manager()

    class Meta:
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(revision__gt=0),
                name="search_revision_positive",
            ),
            models.UniqueConstraint(
                fields=("root", "revision"),
                name="search_root_revision_unique",
            ),
        ]

    def __str__(self):
        return f"Search event {self.pk} revision {self.revision}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise TypeError("Search projection events are immutable")
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError("Search projection events are immutable")
