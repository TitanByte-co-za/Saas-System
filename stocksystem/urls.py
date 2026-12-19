from django.contrib import admin
from django.urls import include, path

urlpatterns = [path("admin/", admin.site.urls), path("", include("accounts.urls")), path("catalog/", include("catalog.urls")), path("inventory/", include("inventory.urls")), path("imports/", include("imports.urls")), path("commerce/", include("commerce.urls"))]
