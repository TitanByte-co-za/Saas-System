from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Sum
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
    for row in stock_availability_queryset(organization).filter(location__is_active=True).select_related("location"):
        bucket = location_totals.get(row.location_id)
        if bucket is not None:
            bucket["on_hand"] += row.on_hand
            bucket["available"] += row.available

    movement_summary = list(StockMovement.objects.filter(
        organization=organization, created_at__gte=since,
    ).values("kind").annotate(
        entries=Count("pk"), net_quantity=Sum("quantity_delta"),
    ).order_by("kind"))

    orders = list(SalesOrder.objects.filter(
        organization=organization, created_at__gte=since,
    ).prefetch_related("lines").order_by("-created_at"))
    order_totals = {"open": Decimal("0.00"), "complete": Decimal("0.00"), "cancelled": Decimal("0.00")}
    for order in orders:
        order_value = sum((line.quantity * line.unit_price for line in order.lines.all()), Decimal("0.00"))
        order_totals[order.status] += order_value

    quote_status = list(Quote.objects.filter(
        organization=organization, created_at__gte=since,
    ).values("status").annotate(count=Count("pk")).order_by("status"))
    approved_pos = PurchaseOrder.objects.filter(organization=organization, status=PurchaseOrder.Status.APPROVED)
    inbound_quantity = approved_pos.values("lines__order_id").aggregate(
        remaining=Sum("lines__quantity") - Sum("lines__quantity_received"),
    )["remaining"] or Decimal("0.000")
    return {
        "days": days,
        "since": since,
        "locations": list(location_totals.values()),
        "movement_summary": movement_summary,
        "order_count": len(orders),
        "order_totals": order_totals,
        "quote_status": quote_status,
        "reorder_count": len(reorder_recommendations(organization)),
        "approved_po_count": approved_pos.count(),
        "approved_inbound_quantity": inbound_quantity,
        "receipt_count": GoodsReceipt.objects.filter(organization=organization, created_at__gte=since).count(),
    }
