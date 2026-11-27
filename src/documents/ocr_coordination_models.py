"""Django-owned OCR intake, generation, mutation and canonical-application state.

These records coordinate the monolith's writer authority. They are separate from
OCR Service processing/checkpoints and do not transfer document ownership to .NET.
"""

from django.db import models
from django.utils import timezone


class OcrIntake(models.Model):
    """Stable ingress/request identity and evidence for applying one remote result to a newly created canonical document."""

    intake_id = models.UUIDField(primary_key=True)
    request_id = models.UUIDField(unique=True)
    ingress_key = models.CharField(max_length=256, unique=True)
    channel = models.CharField(max_length=16)
    input_sha256 = models.CharField(max_length=64)
    original_path = models.TextField()
    initiator_pk = models.PositiveBigIntegerField()
    generation = models.PositiveBigIntegerField(default=1)
    attempt = models.OneToOneField(
        "documents.OcrDeliveryAttempt",
        null=True,
        on_delete=models.PROTECT,
    )
    canonical_pk = models.PositiveBigIntegerField(null=True, unique=True)
    canonical_version = models.CharField(max_length=128, default="")
    mutation = models.ForeignKey(
        "documents.OcrMutation",
        null=True,
        on_delete=models.PROTECT,
    )
    state = models.CharField(max_length=24, default="allocated")
    evidence = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        """Declare database identity, state and uniqueness constraints for this Django-owned coordination record."""

        app_label = "documents"
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(generation__gte=1, generation__lte=9007199254740991),
                name="ocr_intake_generation",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    state__in=[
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
                name="ocr_intake_state",
            ),
        ]

    def __str__(self):
        """Return coordination identity/state without document content or private configuration."""
        return f"OCR intake {self.pk} {self.state}"


class OcrMutationTarget(models.Model):
    """Canonical root generation and current writer token/phase, including retained deletion/admission-freeze state."""

    root_pk = models.PositiveBigIntegerField(primary_key=True)
    generation = models.PositiveBigIntegerField(default=0)
    owner_token = models.UUIDField(null=True)
    phase = models.CharField(max_length=24, default="idle")
    deleted = models.BooleanField(default=False)
    admission_frozen = models.BooleanField(default=False)

    class Meta:
        """Declare database identity, state and uniqueness constraints for this Django-owned coordination record."""

        app_label = "documents"
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(generation__lte=9007199254740991),
                name="ocr_target_generation_bound",
            ),
            models.CheckConstraint(
                condition=models.Q(owner_token__isnull=True, phase="idle")
                | models.Q(
                    owner_token__isnull=False,
                    phase__in=["snapshot", "mutation", "applying", "recovery_required"],
                ),
                name="ocr_target_owner_phase",
            ),
        ]

    def __str__(self):
        """Return coordination identity/state without document content or private configuration."""
        return f"OCR target {self.pk} generation {self.generation}"


class OcrMutation(models.Model):
    """Durable original-writer ownership over an immutable root/generation set and continuation evidence."""

    token = models.UUIDField(primary_key=True)
    roots = models.JSONField()
    generations = models.JSONField()
    kind = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default="owned")
    evidence = models.JSONField(default=dict)
    started_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True)

    class Meta:
        """Declare database identity, state and uniqueness constraints for this Django-owned coordination record."""

        app_label = "documents"
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    state__in=["owned", "complete", "recovery_required"],
                ),
                name="ocr_mutation_state",
            ),
        ]

    def __str__(self):
        """Return coordination identity/state without document content or private configuration."""
        return f"OCR mutation {self.pk} {self.state}"


class OcrApplication(models.Model):
    """Receipt-bound existing-document result awaiting current authorization/source/generation checks and full continuation."""

    attempt = models.OneToOneField(
        "documents.OcrDeliveryAttempt",
        primary_key=True,
        on_delete=models.PROTECT,
    )
    target = models.ForeignKey(OcrMutationTarget, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField()
    selected_pk = models.PositiveBigIntegerField()
    version_string = models.CharField(max_length=128)
    source_sha256 = models.CharField(max_length=64)
    initiator_pk = models.PositiveBigIntegerField()
    origin_reference = models.UUIDField(unique=True)
    policy_revision = models.CharField(max_length=64, default="i7-current-policy/1")
    state = models.CharField(max_length=24, default="waiting")
    mutation = models.ForeignKey(OcrMutation, null=True, on_delete=models.PROTECT)
    receipt = models.ForeignKey(
        "documents.OcrDeliveryReceipt",
        null=True,
        on_delete=models.PROTECT,
    )
    evidence = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        """Declare database identity, state and uniqueness constraints for this Django-owned coordination record."""

        app_label = "documents"
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=["target", "generation"],
                name="ocr_application_target_generation",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    generation__gte=1,
                    generation__lte=9007199254740991,
                ),
                name="ocr_application_generation",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    state__in=[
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
                name="ocr_application_state",
            ),
        ]

    def __str__(self):
        """Return coordination identity/state without document content or private configuration."""
        return f"OCR application {self.pk} generation {self.generation}"
