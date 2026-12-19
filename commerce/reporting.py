from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Sum, F, DecimalField, ExpressionWrapper, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import GoodsReceipt, PurchaseOrder, Quote, SalesOrder
from inventory.models import StockMovement
from inventory.services import reorder_recommendations, stock_availability_queryset
from catalog.models import StockLocation


def operational_report(organization, days=30):
    """Build a modest, current-data operations summary; no forecasting or pricing assumptions."""
    days = days if days in (7, 30, 90) else 30
    since = timezone.now() - timedelta(days=days)
    location_totals = {loc.pk: {"location": loc, "on_hand": Decimal("0.000"), "available": Decimal("0.000")} for loc in StockLocation.objects.filter(organization=organization, is_active=True)}
    for row in stock_availability_queryset(organization).filter(location__is_active=True).values("location_id").annotate(
        on_hand=Sum("on_hand"), available=Sum("available"),
    ):
        if row["location_id"] in location_totals:
            location_totals[row["location_id"]]["on_hand"] = row["on_hand"] or Decimal("0.000")
            location_totals[row["location_id"]]["available"] = row["available"] or Decimal("0.000")

    movement_summary = list(StockMovement.objects.filter(
        organization=organization, created_at__gte=since,
    ).values("kind").annotate(
        entries=Count("pk"), net_quantity=Sum("quantity_delta"),
    ).order_by("kind"))
    movement_labels = dict(StockMovement.Kind.choices)
    for row in movement_summary:
        row["kind_display"] = movement_labels.get(row["kind"], row["kind"])

    order_totals = {"open": Decimal("0.00"), "complete": Decimal("0.00"), "cancelled": Decimal("0.00")}
    amount = ExpressionWrapper(F("lines__quantity") * F("lines__unit_price"), output_field=DecimalField(max_digits=37, decimal_places=5))
    order_statuses = SalesOrder.objects.filter(organization=organization, created_at__gte=since).values("status").annotate(
        order_count=Count("pk", distinct=True), order_value=Coalesce(Sum(amount), Value(Decimal("0.00"))),
    )
    order_count = 0
    for row in order_statuses:
        order_count += row["order_count"]
        order_totals[row["status"]] = row["order_value"]

    quote_status = list(Quote.objects.filter(
        organization=organization, created_at__gte=since,
    ).values("status").annotate(count=Count("pk")).order_by("status"))
    quote_labels = dict(Quote.Status.choices)
    for row in quote_status:
        row["status_display"] = quote_labels.get(row["status"], row["status"])
    approved_pos = PurchaseOrder.objects.filter(organization=organization, status=PurchaseOrder.Status.APPROVED)
    inbound_quantity = approved_pos.values("lines__order_id").aggregate(
        remaining=Sum("lines__quantity") - Sum("lines__quantity_received"),
    )["remaining"] or Decimal("0.000")
    return {
        "days": days,
        "since": since,
        "locations": list(location_totals.values()),
        "movement_summary": movement_summary,
        "order_count": order_count,
        "order_totals": order_totals,
        "quote_status": quote_status,
        "reorder_count": len(reorder_recommendations(organization)),
        "approved_po_count": approved_pos.count(),
        "approved_inbound_quantity": inbound_quantity,
        "receipt_count": GoodsReceipt.objects.filter(organization=organization, created_at__gte=since).count(),
    }
