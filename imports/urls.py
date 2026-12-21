from django.urls import path
from . import views

urlpatterns = [
    path("", views.import_upload, name="import_upload"),
    path("template.csv", views.import_template, name="import_template"),
    path("export.csv", views.export_products, name="export_products"),
    path("purchase-orders/", views.purchase_order_import_upload, name="purchase_order_import_upload"),
    path("purchase-orders/<uuid:batch_id>/", views.purchase_order_import_detail, name="purchase_order_import_detail"),
    path("purchase-orders/<uuid:batch_id>/commit/", views.purchase_order_import_commit, name="purchase_order_import_commit"),
    path("quotes/", views.quote_history_import_upload, name="quote_history_import_upload"),
    path("quotes/<uuid:batch_id>/", views.quote_history_import_detail, name="quote_history_import_detail"),
    path("quotes/<uuid:batch_id>/commit/", views.quote_history_import_commit, name="quote_history_import_commit"),
    path("sales-orders/", views.sales_order_import_upload, name="sales_order_import_upload"),
    path("sales-orders/<uuid:batch_id>/", views.sales_order_import_detail, name="sales_order_import_detail"),
    path("sales-orders/<uuid:batch_id>/commit/", views.sales_order_import_commit, name="sales_order_import_commit"),
    path("<uuid:batch_id>/", views.import_detail, name="import_detail"),
    path("<uuid:batch_id>/rows/<int:row_id>/edit/", views.import_row_edit, name="import_row_edit"),
    path("<uuid:batch_id>/rows/<int:row_id>/use-existing/", views.import_use_existing, name="import_use_existing"),
    path("<uuid:batch_id>/commit/", views.import_commit, name="import_commit"),
    path("<uuid:batch_id>/revalidate/", views.import_revalidate, name="import_revalidate"),
]
