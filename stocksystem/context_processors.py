from django.conf import settings
from accounts.models import Membership
from accounts.services import active_membership

def workspace(request):
    membership = active_membership(request) if request.user.is_authenticated else None
    organizations = Membership.objects.filter(user=request.user, is_active=True).select_related("organization") if request.user.is_authenticated else []
    return {"active_membership": membership, "organizations": organizations,
        "public_signup_enabled":settings.PUBLIC_SIGNUP_ENABLED,
        "enabled_modules": getattr(request, "enabled_modules", set())}
