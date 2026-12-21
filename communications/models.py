import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models import Organization
from commerce.models import Party


class OutboundMessageQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Use the outbox workflow to change a message.")

    def delete(self):
        raise ValidationError("Outbox history cannot be deleted.")

    def bulk_create(self, objs, *args, **kwargs):
        raise ValidationError("Use the outbox workflow to create a message.")


class OutboundMessage(models.Model):
    class Kind(models.TextChoices):
        CUSTOMER = "customer", "Customer"
        SUPPLIER = "supplier", "Supplier"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Delivery failed"
        CANCELLED = "cancelled", "Cancelled"

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="outbound_messages")
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="outbound_messages")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    recipient_name_snapshot = models.CharField(max_length=180)
    recipient_email_snapshot = models.EmailField(max_length=254)
    subject = models.CharField(max_length=180)
    body = models.TextField(max_length=8000)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    idempotency_key = models.UUIDField(default=uuid.uuid4)
    approval_acknowledged = models.BooleanField(default=False)
    approval_basis = models.CharField(max_length=180, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="outbound_messages_created")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="outbound_messages_approved")
    approved_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_attempt_started_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    last_failure_code = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = OutboundMessageQuerySet.as_manager()

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(fields=("organization", "idempotency_key"), name="unique_outbound_key_per_org"),
            models.CheckConstraint(condition=Q(attempt_count__gte=0), name="outbound_attempt_count_nonnegative"),
            models.CheckConstraint(
                condition=Q(status__in=("draft", "approved", "sending", "failed", "cancelled"))
                | Q(status="sent", sent_at__isnull=False),
                name="outbound_sent_timestamp_required",
            ),
        ]
        indexes = [models.Index(fields=("organization", "status", "created_at"), name="outbound_org_status_idx")]

    def clean(self):
        super().clean()
        errors = {}
        if self.party_id and self.organization_id and self.party.organization_id != self.organization_id:
            errors["party"] = "Choose a customer or supplier from this workspace."
        if self.kind == self.Kind.CUSTOMER and self.party_id and self.party.kind != Party.Kind.CUSTOMER:
            errors["party"] = "Choose a customer."
        if self.kind == self.Kind.SUPPLIER and self.party_id and self.party.kind != Party.Kind.SUPPLIER:
            errors["party"] = "Choose a supplier."
        if not self.subject.strip() or "\r" in self.subject or "\n" in self.subject:
            errors["subject"] = "Enter a subject on one line."
        if not self.body.strip():
            errors["body"] = "Enter a message."
        if self.status == self.Status.SENT and not self.sent_at:
            errors["status"] = "A sent message must have a delivery timestamp."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk:
            prior = type(self).objects.filter(pk=self.pk).values(
                "status", "kind", "party_id", "recipient_name_snapshot", "recipient_email_snapshot", "subject", "body",
            ).first()
            if prior and prior["status"] == self.Status.SENT:
                raise ValidationError("Sent communication history is immutable.")
            if prior and any(prior[field] != getattr(self, field) for field in (
                "kind", "party_id", "recipient_name_snapshot", "recipient_email_snapshot", "subject", "body",
            )) and prior["status"] != self.Status.DRAFT:
                raise ValidationError("Approved message content is immutable; create a new draft for changes.")
            allowed = {
                self.Status.DRAFT: {self.Status.APPROVED, self.Status.CANCELLED},
                self.Status.APPROVED: {self.Status.SENDING, self.Status.CANCELLED},
                self.Status.SENDING: {self.Status.SENT, self.Status.FAILED},
                self.Status.FAILED: {self.Status.SENDING, self.Status.CANCELLED},
                self.Status.SENT: set(),
                self.Status.CANCELLED: set(),
            }
            if prior and prior["status"] != self.status and self.status not in allowed.get(prior["status"], set()):
                raise ValidationError("That communication state change is not allowed.")
        elif self.status != self.Status.DRAFT:
            raise ValidationError("Messages must begin as drafts.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Outbox history cannot be deleted.")

    def __str__(self):
        return f"{self.get_kind_display()} message to {self.recipient_email_snapshot} ({self.get_status_display()})"


class DeliveryAttemptQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Delivery attempt history cannot be edited in bulk.")

    def delete(self):
        raise ValidationError("Delivery attempt history cannot be deleted.")

    def bulk_create(self, objs, *args, **kwargs):
        raise ValidationError("Use the outbox workflow to create a delivery attempt.")


class DeliveryAttempt(models.Model):
    class Status(models.TextChoices):
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        INTERRUPTED = "interrupted", "Interrupted"

    message = models.ForeignKey(OutboundMessage, on_delete=models.PROTECT, related_name="attempts")
    attempt_number = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.SENDING)
    failure_code = models.CharField(max_length=64, blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    objects = DeliveryAttemptQuerySet.as_manager()

    class Meta:
        ordering = ("attempt_number",)
        constraints = [models.UniqueConstraint(fields=("message", "attempt_number"), name="unique_outbound_attempt_number")]

    def save(self, *args, **kwargs):
        if self.pk:
            prior = type(self).objects.filter(pk=self.pk).values("status", "message_id", "attempt_number").first()
            allowed_fields = {"status", "failure_code", "finished_at"}
            update_fields = kwargs.get("update_fields")
            if prior is None or prior["status"] != self.Status.SENDING or self.status not in {
                self.Status.SENT, self.Status.FAILED, self.Status.INTERRUPTED,
            } or self.message_id != prior["message_id"] or self.attempt_number != prior["attempt_number"] \
                    or update_fields is None or not set(update_fields) <= allowed_fields:
                raise ValidationError("Only the final result may be added to a delivery attempt.")
        elif self.status != self.Status.SENDING:
            raise ValidationError("A delivery attempt must begin in progress.")
        if self.status == self.Status.SENT and self.failure_code:
            raise ValidationError("A successful delivery attempt cannot have a failure code.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Delivery attempt history cannot be deleted.")
