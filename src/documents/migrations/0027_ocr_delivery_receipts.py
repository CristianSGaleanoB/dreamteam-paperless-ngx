import django.db.models.deletion
import django.utils.timezone
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0026_alter_document_archive_checksum_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="OcrDeliveryAttempt",
            fields=[
                ("request_id", models.UUIDField(primary_key=True, serialize=False)),
                ("request_event_id", models.UUIDField(unique=True)),
                ("generation", models.PositiveBigIntegerField()),
                ("correlation_id", models.UUIDField()),
                ("request_body", models.TextField()),
                ("request_fingerprint", models.CharField(max_length=64)),
                ("route_revision", models.CharField(max_length=128)),
                (
                    "publication_state",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("unknown", "Unknown"),
                            ("confirmed", "Confirmed"),
                            ("rejected", "Rejected"),
                            ("held", "Held"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("ever_unknown", models.BooleanField(default=False)),
                ("ever_confirmed", models.BooleanField(default=False)),
                ("send_count", models.PositiveIntegerField(default=0)),
                ("publication_deadline", models.DateTimeField(null=True)),
                ("publisher_token", models.UUIDField(null=True)),
                ("publisher_expires_at", models.DateTimeField(null=True)),
                ("revision", models.PositiveBigIntegerField(default=0)),
                (
                    "hold_reason",
                    models.CharField(blank=True, default="", max_length=80),
                ),
                ("recovery_metadata", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "default_permissions": (),
                "indexes": [
                    models.Index(
                        fields=["publication_state", "created_at"],
                        name="ocr_attempt_pending_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("generation__gte", 1),
                            ("generation__lte", 9007199254740991),
                        ),
                        name="ocr_attempt_generation",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "publication_state__in",
                                ["pending", "unknown", "confirmed", "rejected", "held"],
                            ),
                        ),
                        name="ocr_attempt_state",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("route_revision", ""), _negated=True),
                            models.Q(("request_body", ""), _negated=True),
                        ),
                        name="ocr_attempt_intent_present",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("ever_confirmed", False),
                            ("publication_state__in", ["confirmed", "held"]),
                            _connector="OR",
                        ),
                        name="ocr_attempt_confirmed_state",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OcrDeliveryReceipt",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("producer", models.CharField(max_length=64, null=True)),
                ("event_id", models.UUIDField(null=True)),
                ("body_digest", models.CharField(max_length=64)),
                ("body", models.TextField(null=True)),
                (
                    "disposition",
                    models.CharField(
                        choices=[
                            ("received", "Received"),
                            ("quarantined", "Quarantined"),
                        ],
                        max_length=16,
                    ),
                ),
                ("reason", models.CharField(blank=True, default="", max_length=80)),
                ("stream_name", models.CharField(max_length=256)),
                ("group_name", models.CharField(max_length=256)),
                ("entry_id", models.CharField(max_length=128)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "attempt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="documents.ocrdeliveryattempt",
                    ),
                ),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("event_id__isnull", False)),
                        fields=("producer", "event_id"),
                        name="ocr_receipt_event_identity",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("disposition", "received")),
                        fields=("attempt",),
                        name="ocr_receipt_terminal",
                    ),
                    models.UniqueConstraint(
                        fields=("stream_name", "group_name", "entry_id", "body_digest"),
                        name="ocr_receipt_delivery_identity",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("attempt__isnull", False),
                                ("body__isnull", False),
                                ("disposition", "received"),
                                ("event_id__isnull", False),
                                ("producer", "ocr-service"),
                                ("reason", ""),
                            ),
                            models.Q(
                                ("body__isnull", True),
                                ("disposition", "quarantined"),
                                ("event_id__isnull", True),
                                ("producer__isnull", True),
                                models.Q(("reason", ""), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="ocr_receipt_disposition",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("stream_name", ""), _negated=True),
                            models.Q(("group_name", ""), _negated=True),
                            models.Q(("entry_id", ""), _negated=True),
                        ),
                        name="ocr_receipt_source_present",
                    ),
                ],
            },
        ),
    ]
