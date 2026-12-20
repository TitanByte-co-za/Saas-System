from django.urls import path
from . import views

urlpatterns = [
    path("", views.movement_list, name="movement_list"),
    path("export.csv", views.movement_export, name="movement_export"),
    path("new/", views.transaction_create, name="transaction_create"),
    path("availability/", views.transaction_availability, name="transaction_availability"),
    path("reorder/", views.reorder_list, name="reorder_list"),
    path("reorder/alerts/<int:alert_id>/acknowledge/", views.reorder_alert_acknowledge, name="reorder_alert_acknowledge"),
    path("reorder/new/", views.reorder_rule_create, name="reorder_rule_create"),
    path("reorder/<int:rule_id>/edit/", views.reorder_rule_edit, name="reorder_rule_edit"),
    path("stocktakes/", views.stocktake_list, name="stocktake_list"),
    path("stocktakes/new/", views.stocktake_create, name="stocktake_create"),
    path("stocktakes/<int:stocktake_id>/worksheet.csv", views.stocktake_worksheet_export, name="stocktake_worksheet_export"),
    path("stocktakes/<int:stocktake_id>/", views.stocktake_detail, name="stocktake_detail"),
]
