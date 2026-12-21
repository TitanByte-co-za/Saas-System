import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models import Organization
from modules.registry import MODULES


class BillingPlan(models.Model):
    """Owner-configured plan data; no price or policy is bundled by code."""

    code = models.SlugField(max_length=48, unique=True)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    module_codes = models.JSONField(default=list, blank=True)
    feature_limits = models.JSONField(default=dict, blank=True)
    trial_days = models.PositiveSmallIntegerField(default=0)
    period_days = models.PositiveSmallIntegerField()
    grace_days = models.PositiveSmallIntegerField(default=0)
    # Optional display metadata only. There is deliberately no default price,
    # currency, tax rate, or provider integration.
    price_minor_units = models.PositiveBigIntegerField(null=True, blank=True)
    currency_code = models.CharField(max_length=3, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "pk")
        constraints = [models.CheckConstraint(condition=Q(period_days__gt=0), name="billing_plan_period_positive")]

    def clean(self):
        super().clean()
        errors = {}
        if not isinstance(self.period_days, int) or self.period_days < 1:
            errors["period_days"] = "Billing period must be at least one day."
        if not isinstance(self.module_codes, list) or any(not isinstance(code, str) for code in self.module_codes):
            errors["module_codes"] = "Choose module codes from the supported module registry."
        else:
            codes = set(self.module_codes)
            if len(codes) != len(self.module_codes):
                errors["module_codes"] = "Do not select a module more than once."
            unknown = codes - set(MODULES)
            if unknown and "module_codes" not in errors:
                errors["module_codes"] = f"Unknown module code(s): {', '.join(sorted(unknown))}."
            elif not unknown and "module_codes" not in errors:
                entitled = codes | {"core"}
                missing = {dependency for code in codes for dependency in MODULES[code].dependencies} - entitled
                if missing:
                    errors["module_codes"] = f"This plan must also include required module(s): {', '.join(sorted(missing))}."
        if not isinstance(self.feature_limits, dict):
            errors["feature_limits"] = "Feature limits must be a JSON object."
        elif any(not isinstance(key, str) or not isinstance(value, int) or isinstance(value, bool) or value < 0
                 for key, value in self.feature_limits.items()):
            errors["feature_limits"] = "Feature limits must map names to non-negative whole-number limits."
        if self.price_minor_units is None and self.currency_code:
            errors["currency_code"] = "A currency is only recorded when a display price is configured."
        if self.price_minor_units is not None and not re.fullmatch(r"[A-Z]{3}", self.currency_code or ""):
            errors["currency_code"] = "Enter a three-letter uppercase currency code for the configured display price."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    @property
    def entitled_module_codes(self):
        return set(self.module_codes) | {"core"}

    def __str__(self):
        return self.name


class OrganizationSubscription(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending activation"
        TRIALING = "trialing", "Trial"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        GRACE = "grace", "Grace period"
        CANCELED = "canceled", "Canceled"
        EXPIRED = "expired", "Expired"

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="subscriptions")
    plan = models.ForeignKey(BillingPlan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    trial_started_at = models.DateTimeField(null=True, blank=True)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_started_at = models.DateTimeField(null=True, blank=True)
    current_period_ends_at = models.DateTimeField(null=True, blank=True)
    grace_ends_at = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end = models.BooleanField(default=False)
    canceled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    ACTIVE_STATES = (Status.PENDING, Status.TRIALING, Status.ACTIVE, Status.PAST_DUE, Status.GRACE)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(fields=("organization",), condition=Q(status__in=("pending", "trialing", "active", "past_due", "grace")), name="unique_current_subscription_per_org"),
            models.CheckConstraint(condition=Q(trial_started_at__isnull=True) | Q(trial_ends_at__gt=models.F("trial_started_at")), name="subscription_trial_dates_ordered"),
            models.CheckConstraint(condition=Q(current_period_started_at__isnull=True) | Q(current_period_ends_at__gt=models.F("current_period_started_at")), name="subscription_period_dates_ordered"),
        ]

    def __str__(self):
        return f"{self.organization} · {self.plan.code} · {self.get_status_display()}"


class ImmutableSubscriptionEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise TypeError("Subscription history events are immutable.")

    def delete(self):
        raise TypeError("Subscription history events are immutable.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError("Subscription history events are immutable.")


class SubscriptionEvent(models.Model):
    class Source(models.TextChoices):
        PLATFORM = "platform", "Platform provisioning"
        TEST = "test", "Simulated test event"
        SCHEDULER = "scheduler", "Scheduled lifecycle job"

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="subscription_events")
    subscription = models.ForeignKey(OrganizationSubscription, on_delete=models.PROTECT, related_name="events")
    idempotency_key = models.CharField(max_length=128)
    event_type = models.CharField(max_length=40)
    source = models.CharField(max_length=16, choices=Source.choices)
    fingerprint = models.CharField(max_length=64)
    from_status = models.CharField(max_length=16, blank=True, default="")
    to_status = models.CharField(max_length=16)
    payload = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="subscription_events_performed")
    occurred_at = models.DateTimeField(default=timezone.now)

    objects = ImmutableSubscriptionEventQuerySet.as_manager()

    class Meta:
        ordering = ("occurred_at", "pk")
        constraints = [models.UniqueConstraint(fields=("organization", "idempotency_key"), name="unique_subscription_event_key_per_org")]
        indexes = [models.Index(fields=("organization", "occurred_at"), name="sub_event_org_time_idx")]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise TypeError("Subscription history events are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError("Subscription history events are immutable.")

    def __str__(self):
        return f"{self.organization} · {self.event_type} · {self.idempotency_key}"
