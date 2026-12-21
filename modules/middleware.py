from django.http import HttpResponseForbidden

from accounts.services import active_membership


# These prefixes cover every URL root in the existing feature apps. Keeping the
# mapping centrally auditable prevents a hidden-navigation-only entitlement.
MODULE_PATHS = (
    ("/catalog/", "catalog"),
    ("/inventory/", "inventory"),
    ("/imports/", "imports"),
    ("/commerce/customers/", "parties"),
    ("/commerce/suppliers/", "parties"),
    ("/commerce/directory-imports/", "parties"),
    ("/commerce/reports/", "reports"),
    ("/commerce/purchases/", "purchasing"),
    ("/commerce/enquiries/", "sales"),
    ("/commerce/invoices/", "sales"),
    ("/commerce/quotes/", "sales"),
    ("/commerce/orders/", "sales"),
    ("/commerce/returns/", "sales"),
    ("/communications/", "communications"),
)


def module_for_path(path):
    return next((code for prefix, code in MODULE_PATHS if path.startswith(prefix)), None)


class OrganizationModuleMiddleware:
    """Enforce active-organization module access before app views query data."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        membership = active_membership(request)
        request.enabled_modules = set()
        if membership:
            from .services import enabled_module_codes
            request.enabled_modules = enabled_module_codes(membership.organization)
            required = module_for_path(request.path_info)
            if required and required not in request.enabled_modules:
                response = HttpResponseForbidden("This workspace feature is disabled or not included.")
                response["Cache-Control"] = "private, no-store"
                response["X-Content-Type-Options"] = "nosniff"
                return response
        return self.get_response(request)
