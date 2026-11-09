from django.db import models
from django.utils import timezone


class PublicationState(models.TextChoices):
    PENDING = "pending"
    UNKNOWN = "unknown"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    HELD = "held"


class ReceiptDisposition(models.TextChoices):
    RECEIVED = "received"
    QUARANTINED = "quarantined"


class OcrDeliveryAttempt(models.Model):
    request_id = models.UUIDField(primary_key=True)
    request_event_id = models.UUIDField(unique=True)
    generation = models.PositiveBigIntegerField()
    correlation_id = models.UUIDField()
    request_body = models.TextField()
    request_fingerprint = models.CharField(max_length=64)
    route_revision = models.CharField(max_length=128)
    publication_state = models.CharField(
        max_length=16,
        choices=PublicationState.choices,
        default=PublicationState.PENDING,
    )
    ever_unknown = models.BooleanField(default=False)
    ever_confirmed = models.BooleanField(default=False)
    send_count = models.PositiveIntegerField(default=0)
    publication_deadline = models.DateTimeField(null=True)
    publisher_token = models.UUIDField(null=True)
    publisher_expires_at = models.DateTimeField(null=True)
    revision = models.PositiveBigIntegerField(default=0)
    hold_reason = models.CharField(max_length=80, default="", blank=True)
    recovery_metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = "documents"
        default_permissions = ()
        indexes = [
            models.Index(
                fields=["publication_state", "created_at"],
                name="ocr_attempt_pending_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(generation__gte=1, generation__lte=9007199254740991),
                name="ocr_attempt_generation",
            ),
            models.CheckConstraint(
                condition=models.Q(publication_state__in=PublicationState.values),
                name="ocr_attempt_state",
            ),
            models.CheckConstraint(
                condition=~models.Q(route_revision="") & ~models.Q(request_body=""),
                name="ocr_attempt_intent_present",
            ),
            models.CheckConstraint(
                condition=models.Q(ever_confirmed=False)
                | models.Q(
                    publication_state__in=[
                        PublicationState.CONFIRMED,
                        PublicationState.HELD,
                    ],
                ),
                name="ocr_attempt_confirmed_state",
            ),
        ]

    def __str__(self):
        return f"OCR delivery {self.request_id} generation {self.generation}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            immutable = (
                "request_event_id",
                "generation",
                "correlation_id",
                "request_body",
                "request_fingerprint",
                "route_revision",
            )
            original = (
                type(self)
                .objects.using(kwargs.get("using") or self._state.db)
                .get(pk=self.pk)
            )
            if any(
                getattr(original, name) != getattr(self, name) for name in immutable
            ):
                raise ValueError("IMMUTABLE_REQUEST")
        return super().save(*args, **kwargs)


class OcrDeliveryReceipt(models.Model):
    attempt = models.ForeignKey(OcrDeliveryAttempt, null=True, on_delete=models.PROTECT)
    producer = models.CharField(max_length=64, null=True)
    event_id = models.UUIDField(null=True)
    body_digest = models.CharField(max_length=64)
    body = models.TextField(null=True)
    disposition = models.CharField(max_length=16, choices=ReceiptDisposition.choices)
    reason = models.CharField(max_length=80, default="", blank=True)
    stream_name = models.CharField(max_length=256)
    group_name = models.CharField(max_length=256)
    entry_id = models.CharField(max_length=128)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = "documents"
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=["producer", "event_id"],
                condition=models.Q(event_id__isnull=False),
                name="ocr_receipt_event_identity",
            ),
            models.UniqueConstraint(
                fields=["attempt"],
                condition=models.Q(disposition=ReceiptDisposition.RECEIVED),
                name="ocr_receipt_terminal",
            ),
            models.UniqueConstraint(
                fields=["stream_name", "group_name", "entry_id", "body_digest"],
                name="ocr_receipt_delivery_identity",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        disposition=ReceiptDisposition.RECEIVED,
                        attempt__isnull=False,
                        producer="ocr-service",
                        event_id__isnull=False,
                        body__isnull=False,
                        reason="",
                    )
                    | (
                        models.Q(
                            disposition=ReceiptDisposition.QUARANTINED,
                            producer__isnull=True,
                            event_id__isnull=True,
                            body__isnull=True,
                        )
                        & ~models.Q(reason="")
                    )
                ),
                name="ocr_receipt_disposition",
            ),
            models.CheckConstraint(
                condition=~models.Q(stream_name="")
                & ~models.Q(group_name="")
                & ~models.Q(entry_id=""),
                name="ocr_receipt_source_present",
            ),
        ]

    def __str__(self):
        return f"OCR receipt {self.pk}: {self.disposition}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("IMMUTABLE_RECEIPT")
        return super().save(*args, **kwargs)
