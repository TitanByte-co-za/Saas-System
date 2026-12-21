from django.urls import path
from . import views

urlpatterns = [path("organizations/modules/", views.module_settings, name="module_settings")]
