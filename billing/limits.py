"""Provider-neutral enforcement for explicitly configured subscription limits."""

from django.db import transaction

from accounts.models import Membership, Organization
from .models import OrganizationSubscription


class UsageLimitExceeded(ValueError):
    """Raised when a workspace tries to add a record beyond its configured limit."""


@transaction.atomic
def enforce_usage_limit(*, organization, resource, exclude_member_user_id=None):
    """Lock a workspace and reject a new product/member when its plan limit is full.

    Missing subscriptions and missing resource keys remain unlimited for legacy
    compatibility. Only explicitly configured keys ``products`` and ``members``
    are supported. Existing records are never deleted or disabled on downgrade.
    Callers must create/reactivate the record in the same outer transaction.
    """
    if resource not in {"products", "members"}:
        raise ValueError("Unsupported subscription usage resource.")
    locked_org = Organization.objects.select_for_update().filter(pk=organization.pk).first()
    if locked_org is None:
        raise UsageLimitExceeded("This workspace is unavailable.")
    subscription = OrganizationSubscription.objects.filter(
        organization=locked_org,
        status__in=(
            OrganizationSubscription.Status.TRIALING,
            OrganizationSubscription.Status.ACTIVE,
            OrganizationSubscription.Status.GRACE,
        ),
    ).select_related("plan").first()
    if subscription is None:
        return
    limit = subscription.plan.feature_limits.get(resource)
    if limit is None:
        return
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        # Plans validate this on save; fail closed if legacy/direct SQL data is bad.
        raise UsageLimitExceeded("The configured workspace usage limit is invalid. Contact the platform administrator.")
    if resource == "products":
        from catalog.models import Product
        used = Product.objects.filter(organization=locked_org, is_archived=False).count()
        label = "product"
    else:
        memberships = Membership.objects.filter(organization=locked_org, is_active=True)
        if exclude_member_user_id is not None:
            memberships = memberships.exclude(user_id=exclude_member_user_id)
        used = memberships.count()
        label = "member"
    if used >= limit:
        plural = "s" if limit != 1 else ""
        raise UsageLimitExceeded(
            f"This workspace has reached its configured limit of {limit} active {label}{plural}. "
            "Contact your workspace owner or platform administrator to review the plan."
        )
