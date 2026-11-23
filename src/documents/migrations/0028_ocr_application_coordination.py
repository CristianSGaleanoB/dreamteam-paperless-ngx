import django.db.models.deletion
import django.utils.timezone
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0027_ocr_delivery_receipts"),
    ]

    operations = [
        migrations.CreateModel(
            name="OcrMutation",
            fields=[
                ("token", models.UUIDField(primary_key=True, serialize=False)),
                ("roots", models.JSONField()),
                ("generations", models.JSONField()),
                ("kind", models.CharField(max_length=64)),
                ("state", models.CharField(default="owned", max_length=24)),
                ("evidence", models.JSONField(default=dict)),
                ("started_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("ended_at", models.DateTimeField(null=True)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("state__in", ["owned", "complete", "recovery_required"]),
                        ),
                        name="ocr_mutation_state",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OcrMutationTarget",
            fields=[
                (
                    "root_pk",
                    models.PositiveBigIntegerField(primary_key=True, serialize=False),
                ),
                ("generation", models.PositiveBigIntegerField(default=0)),
                ("owner_token", models.UUIDField(null=True)),
                ("phase", models.CharField(default="idle", max_length=24)),
                ("deleted", models.BooleanField(default=False)),
                ("admission_frozen", models.BooleanField(default=False)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("generation__lte", 9007199254740991)),
                        name="ocr_target_generation_bound",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("owner_token__isnull", True), ("phase", "idle")),
                            models.Q(
                                ("owner_token__isnull", False),
                                (
                                    "phase__in",
                                    [
                                        "snapshot",
                                        "mutation",
                                        "applying",
                                        "recovery_required",
                                    ],
                                ),
                            ),
                            _connector="OR",
                        ),
                        name="ocr_target_owner_phase",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OcrApplication",
            fields=[
                (
                    "attempt",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        serialize=False,
                        to="documents.ocrdeliveryattempt",
                    ),
                ),
                ("generation", models.PositiveBigIntegerField()),
                ("selected_pk", models.PositiveBigIntegerField()),
                ("version_string", models.CharField(max_length=128)),
                ("source_sha256", models.CharField(max_length=64)),
                ("initiator_pk", models.PositiveBigIntegerField()),
                ("origin_reference", models.UUIDField(unique=True)),
                (
                    "policy_revision",
                    models.CharField(default="i7-current-policy/1", max_length=64),
                ),
                ("state", models.CharField(default="waiting", max_length=24)),
                ("evidence", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="documents.ocrdeliveryreceipt",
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
                (
                    "target",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="documents.ocrmutationtarget",
                    ),
                ),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("target", "generation"),
                        name="ocr_application_target_generation",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("generation__gte", 1),
                            ("generation__lte", 9007199254740991),
                        ),
                        name="ocr_application_generation",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "state__in",
                                [
                                    "waiting",
                                    "ready",
                                    "applying",
                                    "applied",
                                    "superseded",
                                    "authorization_denied",
                                    "quarantined",
                                    "outcome_unknown",
                                    "recovery_required",
                                ],
                            ),
                        ),
                        name="ocr_application_state",
                    ),
                ],
            },
        ),
    ]
