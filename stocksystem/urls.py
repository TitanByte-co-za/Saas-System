from django.contrib import admin
from django.urls import include, path
from . import health
from billing.views import platform_provisioning

urlpatterns = [
    path("health/live/", health.liveness, name="health_live"),
    path("health/ready/", health.readiness, name="health_ready"),
    path("admin/billing/provisioning/", platform_provisioning, name="billing_platform_provisioning"),
    path("admin/", admin.site.urls),
    path("", include("modules.urls")),
    path("", include("accounts.urls")),
    path("catalog/", include("catalog.urls")),
    path("inventory/", include("inventory.urls")),
    path("imports/", include("imports.urls")),
    path("commerce/", include("commerce.urls")),
    path("communications/", include("communications.urls")),
]
