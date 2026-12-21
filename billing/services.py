import hashlib
import json
import re
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import Organization
from modules.registry import MODULES
from modules.services import set_module_entitlement
from .models import BillingPlan, OrganizationSubscription, SubscriptionEvent


class SubscriptionError(ValueError):
    pass


_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")
_CURRENT_STATES = OrganizationSubscription.ACTIVE_STATES
_SUPPORTED_EVENT_TYPES = {"activate", "renew", "payment_failed", "cancel_at_period_end", "resume", "cancel_now", "switch_plan", "expire_due"}


def _validate_key(key):
    if not isinstance(key, str) or not _IDEMPOTENCY_KEY.fullmatch(key):
        raise SubscriptionError("Use an 8–128 character idempotency key containing letters, numbers, period, underscore, colon, or hyphen.")


def _fingerprint(event_type, payload):
    try:
        body = json.dumps({"event_type": event_type, "payload": payload}, sort_keys=True,
                          separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise SubscriptionError("Event details must contain only finite JSON values.") from exc
    if len(body.encode("utf-8")) > 16_384:
        raise SubscriptionError("Event details are too large.")
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def _snapshot(plan):
    return {
        "plan_code": plan.code,
        "module_codes": sorted(plan.entitled_module_codes),
        "period_days": plan.period_days,
        "trial_days": plan.trial_days,
        "grace_days": plan.grace_days,
        "price_minor_units": plan.price_minor_units,
        "currency_code": plan.currency_code,
    }


def _entitled_codes_for(subscription):
    if subscription.status in (OrganizationSubscription.Status.TRIALING, OrganizationSubscription.Status.ACTIVE,
                               OrganizationSubscription.Status.GRACE):
        return subscription.plan.entitled_module_codes
    return {"core"}


def sync_module_entitlements(*, organization, plan, status, actor=None):
    """Apply plan entitlements without overwriting per-workspace activation choices."""
    # A no-trial plan is pending until an explicit activation event. Preserve
    # the legacy/default module set while that external/commercial step is pending.
    if status == OrganizationSubscription.Status.PENDING:
        return
    entitled = plan.entitled_module_codes if status in (
        OrganizationSubscription.Status.TRIALING,
        OrganizationSubscription.Status.ACTIVE,
        OrganizationSubscription.Status.GRACE,
    ) else {"core"}
    # Revoke dependents before dependencies, then grant in dependency order.
    ordered = list(MODULES)
    for code in reversed(ordered):
        if code != "core" and code not in entitled:
            set_module_entitlement(organization=organization, code=code, entitled=False, actor=actor)
    for code in ordered:
        if code != "core" and code in entitled:
            set_module_entitlement(organization=organization, code=code, entitled=True, actor=actor)


def _event_duplicate(*, organization, key, fingerprint):
    existing = SubscriptionEvent.objects.filter(organization=organization, idempotency_key=key).select_related("subscription").first()
    if existing is None:
        return None
    if existing.fingerprint != fingerprint:
        raise SubscriptionError("That idempotency key was already used for a different subscription event.")
    return existing


@transaction.atomic
def start_subscription(*, organization, plan_code, idempotency_key, actor=None, source=SubscriptionEvent.Source.PLATFORM):
    """Provision one subscription record; never creates or processes a charge."""
    _validate_key(idempotency_key)
    if source not in SubscriptionEvent.Source.values:
        raise SubscriptionError("Choose a supported subscription event source.")
    Organization.objects.select_for_update().get(pk=organization.pk)
    try:
        plan = BillingPlan.objects.select_for_update().get(code=plan_code)
    except BillingPlan.DoesNotExist as exc:
        raise SubscriptionError("Choose an active configured plan.") from exc
    payload = {"plan_code": plan.code}
    fingerprint = _fingerprint("subscription_started", payload)
    duplicate = _event_duplicate(organization=organization, key=idempotency_key, fingerprint=fingerprint)
    if duplicate:
        if duplicate.event_type != "subscription_started":
            raise SubscriptionError("That idempotency key was used by a different event type.")
        return duplicate.subscription, duplicate, False
    if not plan.is_active:
        raise SubscriptionError("Choose an active configured plan.")
    if OrganizationSubscription.objects.filter(organization=organization, status__in=_CURRENT_STATES).exists():
        raise SubscriptionError("This workspace already has a current subscription. Switch or cancel it first.")
    now = timezone.now()
    if plan.trial_days:
        status = OrganizationSubscription.Status.TRIALING
        trial_end = now + timedelta(days=plan.trial_days)
        period_start, period_end = now, trial_end
    else:
        status = OrganizationSubscription.Status.PENDING
        trial_end = period_start = period_end = None
    try:
        with transaction.atomic():
            subscription = OrganizationSubscription.objects.create(
                organization=organization, plan=plan, status=status,
                trial_started_at=now if plan.trial_days else None,
                trial_ends_at=trial_end,
                current_period_started_at=period_start,
                current_period_ends_at=period_end,
            )
            sync_module_entitlements(organization=organization, plan=plan, status=status, actor=actor)
            event = SubscriptionEvent.objects.create(
                organization=organization, subscription=subscription, idempotency_key=idempotency_key,
                event_type="subscription_started", source=source, fingerprint=fingerprint,
                from_status="", to_status=status, payload={**payload, "plan": _snapshot(plan)}, actor=actor,
            )
    except IntegrityError as exc:
        # The row constraint is the final defense against concurrent starts.
        raise SubscriptionError("A current subscription was created at the same time. Refresh and review it.") from exc
    return subscription, event, True


def _apply_transition(subscription, event_type, payload, now):
    status = subscription.status
    plan = subscription.plan
    changed = {"status"}
    if event_type in {"activate", "renew"}:
        if status in {OrganizationSubscription.Status.CANCELED, OrganizationSubscription.Status.EXPIRED}:
            raise SubscriptionError("A closed subscription cannot be activated.")
        subscription.status = OrganizationSubscription.Status.ACTIVE
        subscription.current_period_started_at = now
        subscription.current_period_ends_at = now + timedelta(days=plan.period_days)
        subscription.grace_ends_at = None
        subscription.cancel_at_period_end = False
        changed.update(("current_period_started_at", "current_period_ends_at", "grace_ends_at", "cancel_at_period_end"))
    elif event_type == "payment_failed":
        if status in {OrganizationSubscription.Status.CANCELED, OrganizationSubscription.Status.EXPIRED}:
            raise SubscriptionError("A closed subscription cannot enter arrears.")
        if plan.grace_days:
            subscription.status = OrganizationSubscription.Status.GRACE
            subscription.grace_ends_at = now + timedelta(days=plan.grace_days)
            changed.add("grace_ends_at")
        else:
            subscription.status = OrganizationSubscription.Status.PAST_DUE
            subscription.grace_ends_at = None
            changed.add("grace_ends_at")
    elif event_type == "cancel_at_period_end":
        if status not in {OrganizationSubscription.Status.ACTIVE, OrganizationSubscription.Status.TRIALING,
                          OrganizationSubscription.Status.GRACE, OrganizationSubscription.Status.PAST_DUE}:
            raise SubscriptionError("Only a current subscription can be scheduled for cancellation.")
        subscription.cancel_at_period_end = True
        changed.add("cancel_at_period_end")
    elif event_type == "resume":
        if not subscription.cancel_at_period_end:
            raise SubscriptionError("This subscription is not scheduled to end.")
        subscription.cancel_at_period_end = False
        changed.add("cancel_at_period_end")
    elif event_type == "cancel_now":
        if status not in _CURRENT_STATES:
            raise SubscriptionError("This subscription is already closed.")
        subscription.status = OrganizationSubscription.Status.CANCELED
        subscription.canceled_at = now
        subscription.cancel_at_period_end = False
        changed.update(("canceled_at", "cancel_at_period_end"))
    elif event_type == "switch_plan":
        if status not in _CURRENT_STATES:
            raise SubscriptionError("A closed subscription cannot change plans.")
        try:
            target = BillingPlan.objects.get(code=payload.get("plan_code"), is_active=True)
        except BillingPlan.DoesNotExist as exc:
            raise SubscriptionError("Choose an active configured plan.") from exc
        subscription.plan = target
        changed.add("plan")
    elif event_type == "expire_due":
        if status == OrganizationSubscription.Status.TRIALING:
            if not subscription.trial_ends_at or subscription.trial_ends_at > now:
                raise SubscriptionError("The trial has not ended.")
            subscription.status = OrganizationSubscription.Status.EXPIRED
            subscription.canceled_at = None
            changed.add("canceled_at")
        elif status == OrganizationSubscription.Status.GRACE:
            if not subscription.grace_ends_at or subscription.grace_ends_at > now:
                raise SubscriptionError("The grace period has not ended.")
            subscription.status = OrganizationSubscription.Status.EXPIRED
        elif status == OrganizationSubscription.Status.ACTIVE:
            if not subscription.current_period_ends_at or subscription.current_period_ends_at > now:
                raise SubscriptionError("The current period has not ended.")
            if subscription.cancel_at_period_end:
                subscription.status = OrganizationSubscription.Status.CANCELED
                subscription.canceled_at = now
                subscription.cancel_at_period_end = False
                changed.update(("canceled_at", "cancel_at_period_end"))
            elif plan.grace_days:
                subscription.status = OrganizationSubscription.Status.GRACE
                subscription.grace_ends_at = now + timedelta(days=plan.grace_days)
                changed.add("grace_ends_at")
            else:
                subscription.status = OrganizationSubscription.Status.PAST_DUE
        elif status == OrganizationSubscription.Status.PAST_DUE:
            # A no-grace plan can enter PAST_DUE before its paid period ends.
            # Only close it automatically when cancellation was explicitly
            # scheduled and that paid period has elapsed.
            if (not subscription.cancel_at_period_end or not subscription.current_period_ends_at
                    or subscription.current_period_ends_at > now):
                raise SubscriptionError("The past-due subscription is not due for cancellation.")
            subscription.status = OrganizationSubscription.Status.CANCELED
            subscription.canceled_at = now
            subscription.cancel_at_period_end = False
            changed.update(("canceled_at", "cancel_at_period_end"))
        else:
            raise SubscriptionError("This subscription is not due for lifecycle expiry.")
    else:
        raise SubscriptionError("Unsupported simulated subscription event.")
    return changed


@transaction.atomic
def apply_subscription_event(*, organization, idempotency_key, event_type, payload=None,
                             actor=None, source=SubscriptionEvent.Source.TEST, now=None):
    """Apply an idempotent platform/test/scheduler event; no provider is called."""
    _validate_key(idempotency_key)
    if not isinstance(event_type, str) or event_type not in _SUPPORTED_EVENT_TYPES:
        raise SubscriptionError("Choose a supported simulated subscription event.")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise SubscriptionError("Event details must be a JSON object.")
    if source not in SubscriptionEvent.Source.values:
        raise SubscriptionError("Choose a supported subscription event source.")
    fingerprint = _fingerprint(event_type, payload)
    Organization.objects.select_for_update().get(pk=organization.pk)
    duplicate = _event_duplicate(organization=organization, key=idempotency_key, fingerprint=fingerprint)
    if duplicate:
        return duplicate.subscription, duplicate, False
    subscription = OrganizationSubscription.objects.select_for_update().filter(
        organization=organization, status__in=_CURRENT_STATES,
    ).select_related("plan").first()
    if subscription is None:
        raise SubscriptionError("This workspace has no current subscription to update.")
    before = subscription.status
    previous_plan = _snapshot(subscription.plan)
    when = now or timezone.now()
    changed = _apply_transition(subscription, event_type, payload, when)
    subscription.save(update_fields=tuple(changed | {"updated_at"}))
    sync_module_entitlements(organization=organization, plan=subscription.plan, status=subscription.status, actor=actor)
    event_payload = dict(payload)
    event_payload.setdefault("previous_plan", previous_plan)
    event_payload.setdefault("plan", _snapshot(subscription.plan))
    event = SubscriptionEvent.objects.create(
        organization=organization, subscription=subscription, idempotency_key=idempotency_key,
        event_type=event_type, source=source, fingerprint=fingerprint,
        from_status=before, to_status=subscription.status, payload=event_payload, actor=actor,
        occurred_at=when,
    )
    return subscription, event, True


@transaction.atomic
def reconcile_subscription_lifecycle(*, now=None):
    """Expire elapsed trials/cancellations/grace periods without charging anyone."""
    when = now or timezone.now()
    due = []
    for subscription in OrganizationSubscription.objects.filter(
        Q(status__in=(OrganizationSubscription.Status.TRIALING,
                      OrganizationSubscription.Status.ACTIVE,
                      OrganizationSubscription.Status.GRACE))
        | Q(status=OrganizationSubscription.Status.PAST_DUE, cancel_at_period_end=True)
    ).select_related("organization").order_by("pk").iterator(chunk_size=100):
        deadline = (subscription.trial_ends_at if subscription.status == OrganizationSubscription.Status.TRIALING else
                    subscription.grace_ends_at if subscription.status == OrganizationSubscription.Status.GRACE else
                    subscription.current_period_ends_at)
        if deadline and deadline <= when:
            due.append(subscription)
    changed = 0
    for candidate in due:
        boundary = (candidate.trial_ends_at if candidate.status == OrganizationSubscription.Status.TRIALING else
                    candidate.grace_ends_at if candidate.status == OrganizationSubscription.Status.GRACE else
                    candidate.current_period_ends_at)
        key = f"lifecycle:{candidate.pk}:{int(boundary.timestamp())}"
        try:
            _, _, created = apply_subscription_event(
                organization=candidate.organization,
                idempotency_key=key,
                event_type="expire_due",
                payload={"subscription_id": candidate.pk, "deadline": boundary.isoformat()},
                source=SubscriptionEvent.Source.SCHEDULER,
                now=when,
            )
        except SubscriptionError:
            # The due list is only a snapshot. A renewal or other valid
            # transition may have made this candidate no longer due before
            # apply_subscription_event acquires its row lock. Its inner
            # atomic block rolls back to a savepoint, so continue with the
            # remaining tenants rather than aborting the whole sweep.
            continue
        changed += int(created)
    return changed
