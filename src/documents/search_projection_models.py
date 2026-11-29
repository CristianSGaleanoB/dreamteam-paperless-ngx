from django.db import models
from django.utils import timezone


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


class SearchProjectionDelivery(models.Model):
    class State(models.TextChoices):
        PENDING = "pending"
        IN_FLIGHT = "in_flight"
        PUBLISHED = "published"
        FAILED = "failed"
        BLOCKED = "blocked"

    event = models.OneToOneField(
        SearchProjectionEvent,
        primary_key=True,
        on_delete=models.PROTECT,
    )
    state = models.CharField(max_length=12, choices=State, default=State.PENDING)
    attempt_count = models.PositiveIntegerField(default=0)
    prior_attempts = models.PositiveBigIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    claim_token = models.UUIDField(null=True)
    claim_expires_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    stream_entry_id = models.CharField(max_length=41, default="")
    last_error_code = models.CharField(max_length=32, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        indexes = [
            models.Index(
                fields=["state", "next_attempt_at"],
                name="search_delivery_due",
            ),
            models.Index(
                fields=["state", "claim_expires_at"],
                name="search_delivery_expiry",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                name="search_delivery_owner",
                condition=(
                    models.Q(
                        state="in_flight",
                        claim_token__isnull=False,
                        claim_expires_at__isnull=False,
                    )
                    | models.Q(
                        state__in=["pending", "published", "failed", "blocked"],
                        claim_token__isnull=True,
                        claim_expires_at__isnull=True,
                    )
                ),
            ),
            models.CheckConstraint(
                name="search_delivery_receipt",
                condition=(
                    (
                        models.Q(state="published", published_at__isnull=False)
                        & ~models.Q(stream_entry_id="")
                    )
                    | (
                        ~models.Q(state="published")
                        & models.Q(published_at__isnull=True, stream_entry_id="")
                    )
                ),
            ),
        ]

    def __str__(self):
        return f"Search delivery {self.pk} ({self.state})"


class SearchPublicationBarrier(models.Model):
    """Present while publication is paused for an index reconstruction."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    boundary = models.UUIDField()
    engaged_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(id=1),
                name="search_barrier_singleton",
            ),
        ]

    def __str__(self):
        return f"Search publication barrier {self.boundary}"
