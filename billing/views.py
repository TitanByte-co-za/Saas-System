import uuid

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from accounts.models import Organization
from .models import BillingPlan, OrganizationSubscription
from .services import SubscriptionError, apply_subscription_event, start_subscription


_ALLOWED_ACTIONS = {
    "activate", "renew", "payment_failed", "cancel_at_period_end", "resume",
    "cancel_now", "switch_plan",
}


@staff_member_required
@require_http_methods(["GET", "POST"])
def platform_provisioning(request):
    """Superuser-only manual/test provisioning; this view never charges or contacts a provider."""
    if not request.user.is_superuser:
        return HttpResponseForbidden("Platform administrator access is required.")
    if request.method == "POST":
        organization_id = request.POST.get("organization_id", "")
        plan_code = request.POST.get("plan_code", "")
        action = request.POST.get("action", "")
        key = request.POST.get("idempotency_key", "")
        try:
            organization = Organization.objects.get(pk=organization_id)
            if action == "start":
                start_subscription(organization=organization, plan_code=plan_code, idempotency_key=key,
                    actor=request.user)
            elif action in _ALLOWED_ACTIONS:
                payload = {"plan_code": plan_code} if action == "switch_plan" else {}
                apply_subscription_event(organization=organization, idempotency_key=key, event_type=action,
                    payload=payload, actor=request.user)
            else:
                raise SubscriptionError("Choose a supported provisioning action.")
        except (Organization.DoesNotExist, ValueError, TypeError, SubscriptionError) as error:
            messages.error(request, str(error) or "That workspace could not be found.")
        else:
            messages.success(request, "Subscription state and module entitlements updated. No payment was processed.")
        return redirect("billing_platform_provisioning")

    subscriptions = OrganizationSubscription.objects.select_related("organization", "plan").order_by("-created_at", "-pk")[:100]
    return render(request, "billing/platform_provisioning.html", {
        "organizations": Organization.objects.order_by("name", "pk")[:100],
        "plans": BillingPlan.objects.filter(is_active=True).order_by("name", "pk"),
        "subscriptions": subscriptions,
        "idempotency_key": uuid.uuid4(),
        "actions": _ALLOWED_ACTIONS,
    })
