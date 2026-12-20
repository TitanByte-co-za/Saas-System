from django.urls import path
from . import views

urlpatterns = [
    path("", views.import_upload, name="import_upload"),
    path("template.csv", views.import_template, name="import_template"),
    path("export.csv", views.export_products, name="export_products"),
    path("<uuid:batch_id>/", views.import_detail, name="import_detail"),
    path("<uuid:batch_id>/rows/<int:row_id>/edit/", views.import_row_edit, name="import_row_edit"),
    path("<uuid:batch_id>/rows/<int:row_id>/use-existing/", views.import_use_existing, name="import_use_existing"),
    path("<uuid:batch_id>/commit/", views.import_commit, name="import_commit"),
    path("<uuid:batch_id>/revalidate/", views.import_revalidate, name="import_revalidate"),
]
