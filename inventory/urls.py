from django.urls import path
from . import views

urlpatterns = [
    path("", views.movement_list, name="movement_list"),
    path("insights/", views.stock_insights, name="stock_insights"),
    path("insights/export.csv", views.stock_insights_export, name="stock_insights_export"),
    path("export.csv", views.movement_export, name="movement_export"),
    path("new/", views.transaction_create, name="transaction_create"),
    path("availability/", views.transaction_availability, name="transaction_availability"),
    path("reorder/", views.reorder_list, name="reorder_list"),
    path("reorder/alerts/<int:alert_id>/acknowledge/", views.reorder_alert_acknowledge, name="reorder_alert_acknowledge"),
    path("reorder/new/", views.reorder_rule_create, name="reorder_rule_create"),
    path("reorder/<int:rule_id>/edit/", views.reorder_rule_edit, name="reorder_rule_edit"),
    path("stocktakes/", views.stocktake_list, name="stocktake_list"),
    path("stocktakes/new/", views.stocktake_create, name="stocktake_create"),
    path("stocktakes/cycles/new/",views.stocktake_cycle_create,name="stocktake_cycle_create"),
    path("stocktakes/cycles/<int:cycle_id>/",views.stocktake_cycle_detail,name="stocktake_cycle_detail"),
    path("stocktakes/cycles/<int:cycle_id>/export.csv",views.stocktake_cycle_export,name="stocktake_cycle_export"),
    path("stocktakes/<int:stocktake_id>/worksheet.csv", views.stocktake_worksheet_export, name="stocktake_worksheet_export"),
    path("stocktakes/<int:stocktake_id>/replace-cycle-location/",views.stocktake_cycle_replace,name="stocktake_cycle_replace"),
    path("stocktakes/<int:stocktake_id>/", views.stocktake_detail, name="stocktake_detail"),
]
