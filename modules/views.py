from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from accounts.models import Membership
from accounts.services import membership_required
from billing.models import OrganizationSubscription
from .registry import MODULES
from .services import ModuleConfigurationError, module_states, set_module_enabled


@membership_required({Membership.Role.OWNER, Membership.Role.ADMIN})
@require_http_methods(["GET", "POST"])
def module_settings(request):
    organization = request.membership.organization
    if request.method == "POST":
        code = request.POST.get("module_code", "")
        raw_enabled = request.POST.get("enabled", "")
        if raw_enabled not in {"true", "false"}:
            messages.error(request, "Choose whether to enable or disable the module.")
        else:
            try:
                set_module_enabled(
                    organization=organization,
                    actor=request.user,
                    code=code,
                    enabled=raw_enabled == "true",
                )
            except ModuleConfigurationError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, f"{MODULES[code].name} module settings saved.")
        return redirect("module_settings")
    subscription = OrganizationSubscription.objects.filter(organization=organization).select_related("plan").first()
    return render(request, "modules/settings.html", {
        "module_states": module_states(organization),
        "subscription": subscription,
    })
