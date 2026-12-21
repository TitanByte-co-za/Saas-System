from datetime import timedelta
from decimal import Decimal
import csv
import io
from itertools import chain

from django.db.models import Count, Sum, F, DecimalField, ExpressionWrapper, Value, OuterRef, Subquery, Q, Exists
from django.db.models import Prefetch
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import DispatchLine, DispatchRequest, GoodsReceipt, Party, PurchaseOrder, PurchaseOrderLine, Quote, QuoteLine, SalesOrder, SalesOrderLine, SalesReturn, SalesReturnLine, SupplierReturn, SupplierReturnLine
from catalog.models import Product
from inventory.models import StockBalance, StockMovement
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
        organization=organization, product__organization=organization, created_at__gte=since,
    ).values("kind","product__unit").annotate(
        entries=Count("pk"), net_quantity=Sum("quantity_delta"),
    ).order_by("kind","product__unit"))
    movement_labels = dict(StockMovement.Kind.choices)
    for row in movement_summary:
        row["kind_display"] = movement_labels.get(row["kind"], row["kind"])

    durable_dispatch_lines=DispatchLine.objects.filter(dispatch_request__organization=organization,
        dispatch_request__created_at__gte=since,sales_order_line__order__organization=organization,
        sales_order_line__product__organization=organization)
    dispatch_summary=durable_dispatch_lines.aggregate(
        dispatch_count=Count("dispatch_request_id",distinct=True),
        line_count=Count("pk"),
    )
    durable_dispatch_by_unit=list(durable_dispatch_lines.values("sales_order_line__product__unit").annotate(
        line_count=Count("pk"),quantity=Sum("quantity")).order_by("sales_order_line__product__unit"))
    linked_issue_transactions=durable_dispatch_lines.values("stock_transaction_id")
    other_issue_by_unit=list(StockMovement.objects.filter(organization=organization,product__organization=organization,
        kind=StockMovement.Kind.ISSUE,
        created_at__gte=since).exclude(transaction_id__in=linked_issue_transactions).values("product__unit").annotate(
            movement_count=Count("pk"),quantity=Sum(ExpressionWrapper(-F("quantity_delta"),
                output_field=DecimalField(max_digits=18,decimal_places=3)))).order_by("product__unit"))

    order_totals = {"draft": Decimal("0.00"), "open": Decimal("0.00"), "complete": Decimal("0.00"), "cancelled": Decimal("0.00")}
    amount = ExpressionWrapper(F("lines__quantity") * F("lines__unit_price"), output_field=DecimalField(max_digits=37, decimal_places=5))
    order_statuses = SalesOrder.objects.filter(organization=organization, created_at__gte=since).values("status").annotate(
        order_count=Count("pk", distinct=True), order_value=Coalesce(Sum(amount), Value(Decimal("0.00"))),
    )
    order_count = 0
    for row in order_statuses:
        order_count += row["order_count"]
        order_totals[row["status"]] = row["order_value"]

    no_issue_stock=no_issue_stock_products(organization,since)
    no_issue_stock_count=no_issue_stock.count()

    quote_status = list(Quote.objects.filter(
        organization=organization, created_at__gte=since,
    ).values("status").annotate(count=Count("pk")).order_by("status"))
    quote_labels = dict(Quote.Status.choices)
    for row in quote_status:
        row["status_display"] = quote_labels.get(row["status"], row["status"])
    approved_pos = PurchaseOrder.objects.filter(organization=organization, status=PurchaseOrder.Status.APPROVED)
    approved_inbound_by_unit=list(PurchaseOrderLine.objects.filter(order__organization=organization,
        order__status=PurchaseOrder.Status.APPROVED,product__organization=organization).annotate(
            remaining=F("quantity")-F("quantity_received")).filter(remaining__gt=0).values("product__unit").annotate(
                line_count=Count("pk"),remaining_quantity=Sum("remaining")).order_by("product__unit"))
    approved_inbound_line_count=sum(item["line_count"] for item in approved_inbound_by_unit)
    return {
        "days": days,
        "since": since,
        "locations": list(location_totals.values()),
        "movement_summary": movement_summary,
        "durable_dispatch_count": dispatch_summary["dispatch_count"],
        "durable_dispatch_line_count": dispatch_summary["line_count"],
        "durable_dispatch_by_unit": durable_dispatch_by_unit,
        "unlinked_issue_by_unit": other_issue_by_unit,
        "order_count": order_count,
        "order_totals": order_totals,
        "quote_status": quote_status,
        "reorder_count": len(reorder_recommendations(organization)),
        "approved_po_count": approved_pos.count(),
        "approved_inbound_by_unit": approved_inbound_by_unit,
        "approved_inbound_line_count": approved_inbound_line_count,
        "receipt_count": GoodsReceipt.objects.filter(organization=organization, created_at__gte=since).count(),
        "no_issue_stock_products": list(no_issue_stock[:100]),
        "no_issue_stock_count": no_issue_stock_count,
    }


def operational_report_csv(organization, days=30):
    """Export the existing operational summary without inventing accounting fields."""
    report = operational_report(organization, days)
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    def row(*values):
        safe = []
        for value in values:
            text = str(value if value is not None else "")
            if not isinstance(value, (int, Decimal)) and text.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
                text = "'" + text
            safe.append(text)
        writer.writerow(safe)

    row("TitanByte StockSystem operations report", f"Last {report['days']} days")
    row("Note", "Order amounts have no configured currency and are not invoiced revenue.")
    row("Note", "Quantity groups use each product's current configured unit; historical unit changes are not snapshotted.")
    row("Section", "Metric", "Value")
    row("Activity", "orders_created", report["order_count"])
    row("Activity", "stock_receipts", report["receipt_count"])
    row("Activity", "replenishment_suggestions", report["reorder_count"])
    row("Sales fulfillment", "dispatches with saved item details", report["durable_dispatch_count"])
    row("Sales fulfillment", "saved dispatched item lines", report["durable_dispatch_line_count"])
    for item in report["durable_dispatch_by_unit"]:
        row("Sales fulfillment", "dispatched quantity", item["sales_order_line__product__unit"],
            "saved_lines", item["line_count"], "quantity", item["quantity"])
    for item in report["unlinked_issue_by_unit"]:
        row("Stock issues without durable dispatch details", item["product__unit"],
            "movements", item["movement_count"], "quantity", item["quantity"])
    for item in report["movement_summary"]:
        row("Stock movement", item["kind_display"], item["product__unit"],
            "entries", item["entries"], "net_quantity", item["net_quantity"])
    row("Purchasing", "approved_purchase_orders", report["approved_po_count"])
    row("Purchasing", "approved_inbound_line_count", report["approved_inbound_line_count"])
    for item in report["approved_inbound_by_unit"]:
        row("Approved inbound by product unit",item["product__unit"],"open_lines",item["line_count"],"remaining_quantity",item["remaining_quantity"])
    for status, value in sorted(report["order_totals"].items()):
        row("Sales order value (currency not configured)", status, value)
    for item in report["quote_status"]:
        row("Quote pipeline", item["status_display"], item["count"])
    for item in report["locations"]:
        row("Location stock", item["location"].name, "on_hand", item["on_hand"])
        row("Location stock", item["location"].name, "available", item["available"])
    row("Stock attention", "Products with positive on-hand and no recorded issue in selected period", report["no_issue_stock_count"])
    for product in no_issue_stock_products(organization,report["since"]).iterator(chunk_size=300):
        row("No recorded issue",product.primary_code,product.name,product.on_hand_total,
            product.last_issue_at.isoformat() if product.last_issue_at else "No issue recorded")
    return output.getvalue()


def no_issue_stock_products(organization,since):
    """Active products with positive recorded on-hand and no issue in this window."""
    totals=StockBalance.objects.filter(organization=organization,product_id=OuterRef("pk")).order_by().values("product_id").annotate(
        total=Sum("on_hand")).values("total")[:1]
    recent_issues=StockMovement.objects.filter(organization=organization,kind=StockMovement.Kind.ISSUE,
        created_at__gte=since).values("product_id")
    last_issue=StockMovement.objects.filter(organization=organization,kind=StockMovement.Kind.ISSUE,
        product_id=OuterRef("pk")).order_by("-created_at","-pk").values("created_at")[:1]
    return Product.objects.filter(organization=organization,is_archived=False).annotate(
        on_hand_total=Subquery(totals),last_issue_at=Subquery(last_issue)).filter(
            on_hand_total__gt=0).exclude(pk__in=recent_issues).select_related("category").prefetch_related(
                "codes").order_by(F("last_issue_at").asc(nulls_first=True),"name","pk")


def party_directory_csv(organization, kind):
    """Export one tenant's complete supplier or customer directory."""
    if kind not in (Party.Kind.CUSTOMER, Party.Kind.SUPPLIER):
        raise ValueError("Unsupported party directory.")
    output=io.StringIO(newline="")
    writer=csv.writer(output)
    writer.writerow(("name","email","phone","status"))
    for party in Party.objects.filter(organization=organization,kind=kind).order_by("name","pk"):
        values=(party.name,party.email,party.phone,"archived" if party.is_archived else "active")
        safe=[]
        for value in values:
            text=str(value or "")
            if text.lstrip().startswith(("=","+","-","@","\t","\r")):
                text="'"+text
            safe.append(text)
        writer.writerow(safe)
    return output.getvalue()


COMMERCIAL_EXPORT_COLUMNS=(
    "record_type","record_id","line_id","status","created_at","reviewed_at","expected_delivery_date","related_record_id",
    "party_name","location_name","reason","product_code","product_description","product_unit","product_unit_verified","quantity",
    "quantity_received","restock_quantity","unit_price_amount_no_currency_or_tax","price_note","quantity_dispatched","fulfillment_history_complete",
)


def commercial_export_queryset(organization,kind):
    """Return a tenant-scoped, chunk-iterable document queryset with line relations."""
    if kind=="quotes":
        lines=QuoteLine.objects.filter(product__organization=organization).select_related("product").prefetch_related("product__codes").order_by("pk")
        return Quote.objects.filter(organization=organization,customer__organization=organization).select_related("customer").prefetch_related(Prefetch("lines",queryset=lines)).order_by("pk")
    if kind=="orders":
        amount_field=DecimalField(max_digits=18,decimal_places=3)
        dispatched=DispatchLine.objects.filter(sales_order_line_id=OuterRef("pk")).order_by().values("sales_order_line_id").annotate(
            total=Sum("quantity"),
        ).values("total")[:1]
        incomplete_dispatch=DispatchRequest.objects.filter(
            sales_order_id=OuterRef("order_id"),lines__isnull=True,
        )
        lines=SalesOrderLine.objects.filter(product__organization=organization).annotate(
            quantity_dispatched=Coalesce(
                Subquery(dispatched,output_field=amount_field),
                Value(Decimal("0.000"),output_field=amount_field),
                output_field=amount_field,
            ),
            fulfillment_history_complete=~Exists(incomplete_dispatch),
        ).select_related("product").prefetch_related("product__codes").order_by("pk")
        return SalesOrder.objects.filter(organization=organization,customer__organization=organization,location__organization=organization).select_related("customer","location").prefetch_related(Prefetch("lines",queryset=lines)).order_by("pk")
    if kind=="purchase-orders":
        lines=PurchaseOrderLine.objects.filter(product__organization=organization).select_related("product").prefetch_related("product__codes").order_by("pk")
        return PurchaseOrder.objects.filter(organization=organization,supplier__organization=organization,location__organization=organization).select_related("supplier","location").prefetch_related(Prefetch("lines",queryset=lines)).order_by("pk")
    if kind=="returns":
        lines=SalesReturnLine.objects.filter(order_line__product__organization=organization).select_related("order_line__product").prefetch_related("order_line__product__codes").order_by("pk")
        return SalesReturn.objects.filter(organization=organization,order__organization=organization,order__customer__organization=organization,order__location__organization=organization).select_related("order__customer","order__location").prefetch_related(Prefetch("lines",queryset=lines)).order_by("pk")
    if kind=="supplier-returns":
        lines=SupplierReturnLine.objects.filter(purchase_order_line__product__organization=organization).select_related("purchase_order_line__product").prefetch_related("purchase_order_line__product__codes").order_by("pk")
        return SupplierReturn.objects.filter(organization=organization,purchase_order__organization=organization,
            purchase_order__supplier__organization=organization,purchase_order__location__organization=organization).select_related(
                "purchase_order__supplier","purchase_order__location").prefetch_related(Prefetch("lines",queryset=lines)).order_by("pk")
    if kind=="deliveries":
        lines=DispatchLine.objects.filter(sales_order_line__order__organization=organization).order_by("pk")
        return DispatchRequest.objects.filter(organization=organization).filter(
            Q(sales_order__isnull=True) | Q(sales_order__organization=organization,
                sales_order__customer__organization=organization,sales_order__location__organization=organization)
        ).select_related(
                "sales_order").prefetch_related(Prefetch("lines",queryset=lines)).order_by("pk")
    raise ValueError("Unsupported commercial export.")


def commercial_export_rows(organization,kind):
    """Yield uniform document/line rows; an empty document still yields its header row."""
    # A historical dispatch request without a sales_order FK cannot be
    # attributed to any one order. Conservatively mark all exported order
    # fulfillment histories incomplete for this workspace in that case.
    unlinked_legacy_dispatch = kind=="orders" and DispatchRequest.objects.filter(
        organization=organization, sales_order__isnull=True,
    ).exists()
    for record in commercial_export_queryset(organization,kind).iterator(chunk_size=50):
        expected_delivery_date = ""
        if kind=="quotes":
            party=record.customer.name; location=""; reason=""; reviewed=""; related=""
            price_note="Saved amount only; currency and tax are not configured. The product unit is considered historically verified only when the product record has not been edited since quote creation."
            line_rows=((line.pk,line.product.primary_code,line.description,line.product.unit,
                "true" if line.product.updated_at <= record.created_at else "false",
                line.quantity,"","",line.unit_price) for line in record.lines.all())
        elif kind=="orders":
            party=record.customer.name; location=record.location.name; reason=""; reviewed=""; related=str(record.source_quote_id or "")
            price_note="Saved amount only; currency and tax are not configured."
            line_rows=((line.pk,line.product.primary_code,line.description or line.product.name,line.product.unit,
                "true" if line.product.updated_at <= record.created_at else "false",
                line.quantity,"","",line.unit_price,line.quantity_dispatched,
                line.fulfillment_history_complete and not unlinked_legacy_dispatch) for line in record.lines.all())
        elif kind=="purchase-orders":
            party=record.supplier.name; location=record.location.name; reason=""; reviewed=""; related=""
            expected_delivery_date=record.expected_delivery_date.isoformat() if record.expected_delivery_date else ""
            price_note="No purchase order unit price is stored."
            line_rows=((line.pk,line.product.primary_code,line.description or line.product.name,line.product.unit,
                "true" if line.product.updated_at <= record.created_at else "false",line.quantity,line.quantity_received,"","") for line in record.lines.all())
        elif kind=="returns":
            party=record.order.customer.name; location=record.order.location.name; reason=record.reason
            reviewed=record.reviewed_at.isoformat() if record.reviewed_at else ""; related=str(record.order_id)
            price_note="No return price, refund, currency, or tax amount is stored."
            line_rows=((line.pk,line.order_line.product.primary_code,line.order_line.description or line.order_line.product.name,
                line.order_line.product.unit,"",line.quantity,"",line.restock_quantity,"") for line in record.lines.all())
        elif kind=="supplier-returns":
            party=record.purchase_order.supplier.name; location=record.purchase_order.location.name; reason=record.reason
            reviewed=record.dispatched_at.isoformat() if record.dispatched_at else ""; related=str(record.purchase_order_id)
            price_note="No supplier credit, refund, currency, or tax amount is stored."
            line_rows=((line.pk,line.purchase_order_line.product.primary_code,line.purchase_order_line.description or line.purchase_order_line.product.name,
                line.purchase_order_line.product.unit,"",line.quantity,"","","") for line in record.lines.all())
        else:
            party=record.customer_name_snapshot; location=record.location_name_snapshot; reason=""; reviewed=""; related=str(record.sales_order_id or "")
            price_note="No price, currency, tax, or payment amount is stored."
            line_rows=((line.pk,line.product_code_snapshot,line.description_snapshot,line.sales_order_line.product.unit,"",line.quantity,"","","") for line in record.lines.all())
        status="dispatched" if kind=="deliveries" else record.status
        line_rows=iter(line_rows)
        first_line=next(line_rows,None)
        if first_line is None:
            line_rows=("","","","","","","","","")
            line_rows=(line_rows,)
        else:
            line_rows=chain((first_line,),line_rows)
        for line_id,code,description,unit,unit_verified,quantity,received,restock,unit_price,*extra in line_rows:
            yield (kind,str(record.pk),line_id,status,record.created_at.isoformat(),reviewed,expected_delivery_date,related,
                party,location,reason,code,description,unit,unit_verified,quantity,received,restock,unit_price,price_note,
                extra[0] if extra else "", extra[1] if len(extra) > 1 else "")
