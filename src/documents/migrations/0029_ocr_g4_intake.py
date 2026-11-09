import django.db.models.deletion
import django.utils.timezone
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0028_ocr_application_coordination"),
    ]

    operations = [
        migrations.CreateModel(
            name="OcrIntake",
            fields=[
                ("intake_id", models.UUIDField(primary_key=True, serialize=False)),
                ("request_id", models.UUIDField(unique=True)),
                ("ingress_key", models.CharField(max_length=256, unique=True)),
                ("channel", models.CharField(max_length=16)),
                ("input_sha256", models.CharField(max_length=64)),
                ("original_path", models.TextField()),
                ("initiator_pk", models.PositiveBigIntegerField()),
                ("generation", models.PositiveBigIntegerField(default=1)),
                (
                    "canonical_pk",
                    models.PositiveBigIntegerField(null=True, unique=True),
                ),
                ("canonical_version", models.CharField(default="", max_length=128)),
                ("state", models.CharField(default="allocated", max_length=24)),
                ("evidence", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "attempt",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="documents.ocrdeliveryattempt",
                    ),
                ),
                (
                    "mutation",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="documents.ocrmutation",
                    ),
                ),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("generation__gte", 1),
                            ("generation__lte", 9007199254740991),
                        ),
                        name="ocr_intake_generation",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "state__in",
                                [
                                    "allocated",
                                    "waiting",
                                    "ready",
                                    "applying",
                                    "bound",
                                    "applied",
                                    "duplicate",
                                    "excluded",
                                    "outcome_unknown",
                                    "quarantined",
                                    "recovery_required",
                                ],
                            ),
                        ),
                        name="ocr_intake_state",
                    ),
                ],
            },
        ),
    ]
