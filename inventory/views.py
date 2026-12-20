from decimal import Decimal
import csv
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Max
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import get_valid_filename
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from accounts.services import STOCK_ROLES, membership_required
from catalog.models import Product, ProductCode, StockLocation
from .forms import StockTransactionForm
from .models import StockBalance, StockMovement, Stocktake, StockTransaction
from .services import StockError, apply_stock_transaction, set_stock_count, stock_availability_queryset

@membership_required()
def movement_list(request):
    organization = request.membership.organization
    transactions = Paginator(StockTransaction.objects.filter(organization=organization).select_related("created_by").prefetch_related("movements__product__codes", "movements__location"), 50).get_page(request.GET.get("transactions_page"))
    balances = Paginator(stock_availability_queryset(organization).select_related("product", "location").prefetch_related("product__codes").order_by("product__name", "location__name"), 100).get_page(request.GET.get("balances_page"))
    return render(request, "inventory/movement_list.html", {
        "transactions": transactions, "balances": balances,
        "transactions_previous_url": _page_url(request, transactions, "transactions_page", "previous"),
        "transactions_next_url": _page_url(request, transactions, "transactions_page", "next"),
        "balances_previous_url": _page_url(request, balances, "balances_page", "previous"),
        "balances_next_url": _page_url(request, balances, "balances_page", "next"),
    })

class _CsvEcho:
    def write(self,value):
        return value

def _movement_csv_value(value):
    if isinstance(value,(int,Decimal)):
        return value
    text=str(value if value is not None else "")
    return "'"+text if text.lstrip().startswith(("=","+","-","@","\t","\r")) else text

@membership_required()
@require_GET
def movement_export(request):
    """Download the current tenant's complete signed stock movement ledger."""
    organization=request.membership.organization
    movements=StockMovement.objects.filter(
        organization=organization,transaction__organization=organization,
        product__organization=organization,location__organization=organization,
    ).select_related("transaction","transaction__created_by","product","location").prefetch_related(
        "product__codes",
    ).order_by("created_at","pk").iterator(chunk_size=500)
    writer=csv.writer(_CsvEcho())
    def rows():
        yield writer.writerow(("movement_id","transaction_id","created_at","transaction_kind","movement_kind",
            "reason","recorded_by","product_code","product_name","unit","location_code","location_name","quantity_delta"))
        for movement in movements:
            values=(movement.pk,movement.transaction_id,movement.created_at.isoformat(),movement.transaction.kind,
                movement.kind,movement.transaction.reason,movement.transaction.created_by.get_full_name() or movement.transaction.created_by.username,
                movement.product.primary_code,movement.product.name,movement.product.unit,movement.location.code,
                movement.location.name,movement.quantity_delta)
            yield writer.writerow([_movement_csv_value(value) for value in values])
    response=StreamingHttpResponse(rows(),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="{get_valid_filename(organization.slug)}-stock-movements.csv"'
    response["X-Content-Type-Options"]="nosniff"
    response["Cache-Control"]="private, no-store"
    return response

def _page_url(request, page, parameter, direction):
    if direction == "previous" and not page.has_previous():
        return ""
    if direction == "next" and not page.has_next():
        return ""
    params = request.GET.copy()
    params[parameter] = page.previous_page_number() if direction == "previous" else page.next_page_number()
    return f"{request.path}?{params.urlencode()}"

@membership_required(STOCK_ROLES)
@require_http_methods(["GET", "POST"])
def transaction_create(request):
    organization = request.membership.organization
    initial={}
    if request.method=="GET":
        requested_product=request.GET.get("product")
        if requested_product and requested_product.isdecimal():
            initial_product=Product.objects.filter(organization=organization,is_archived=False,pk=requested_product).values_list("pk",flat=True).first()
            if initial_product is not None:
                initial["product"]=initial_product
    form = StockTransactionForm(request.POST or None, organization=organization, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        quantity = data["quantity"]
        if data["kind"] == "receive":
            changes = [(data["source_location"], abs(quantity))]
        elif data["kind"] == "issue":
            changes = [(data["source_location"], -abs(quantity))]
        elif data["kind"] == "adjust":
            if data.get("adjustment_mode")=="count":
                location=data["source_location"]
                current=StockBalance.objects.filter(organization=organization,product=data["product"],location=location).values_list("on_hand",flat=True).first() or Decimal("0.000")
                try:
                    record,created=set_stock_count(organization=organization,actor=request.user,
                        product_id=data["product"].pk,location_id=location.pk,counted_quantity=quantity,
                        expected_on_hand=current,reason=data["reason"],idempotency_key=data["idempotency_key"])
                except (StockError,IntegrityError) as error:
                    form.add_error(None,str(error))
                else:
                    if record is None:
                        messages.info(request,"The physical count matches current stock. No ledger change was needed.")
                    else:
                        messages.success(request,"Stock transaction recorded." if created else "This stock request was already recorded; no duplicate was created.")
                    return redirect("movement_list")
                return render(request,"inventory/transaction_form.html",{"form":form})
            else:
                changes = [(data["source_location"], quantity)]
        else:
            changes = [(data["source_location"], -abs(quantity)), (data["destination_location"], abs(quantity))]
        try:
            record, created = apply_stock_transaction(organization=organization, actor=request.user, product_id=data["product"].pk, kind=data["kind"], changes=changes, reason=data["reason"], idempotency_key=data["idempotency_key"])
        except (StockError, IntegrityError) as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Stock transaction recorded." if created else "This stock request was already recorded; no duplicate was created.")
            return redirect("movement_list")
    return render(request, "inventory/transaction_form.html", {"form": form})

@membership_required(STOCK_ROLES)
@require_http_methods(["GET"])
def transaction_availability(request):
    organization=request.membership.organization
    def unavailable():
        response=JsonResponse({"error":"Stock information is unavailable for that product, code, or location."},status=404)
        response["Cache-Control"]="private, no-store"
        response["X-Content-Type-Options"]="nosniff"
        return response
    location_id=request.GET.get("location","")
    location=StockLocation.objects.filter(organization=organization,is_active=True,pk=location_id).first()
    if location is None:
        return unavailable()
    scan_code="".join(request.GET.get("scan_code","").split()).upper()
    product_id=request.GET.get("product","")
    if scan_code:
        code=ProductCode.objects.filter(organization=organization,code=scan_code,
            product__organization=organization,product__is_archived=False).first()
        if code is None:
            return unavailable()
        product_id=code.product_id
    product=Product.objects.filter(organization=organization,is_archived=False,pk=product_id).first()
    if product is None:
        return unavailable()
    balance=stock_availability_queryset(organization).filter(product_id=product.pk,location_id=location.pk).values(
        "on_hand","reserved","available").first()
    values=balance or {"on_hand":Decimal("0.000"),"reserved":Decimal("0.000"),"available":Decimal("0.000")}
    response=JsonResponse({"product":product.name,"unit":product.unit,
        "on_hand":format(values["on_hand"].quantize(Decimal("0.001")),"f"),
        "reserved":format(values["reserved"].quantize(Decimal("0.001")),"f"),
        "available":format(values["available"].quantize(Decimal("0.001")),"f")})
    response["Cache-Control"]="private, no-store"
    response["X-Content-Type-Options"]="nosniff"
    return response

@membership_required()
def reorder_list(request):
    from django.core import signing
    from .models import ReorderRule
    from .alerts import reconcile_reorder_alerts
    organization = request.membership.organization
    rules = ReorderRule.objects.filter(organization=organization).select_related("product", "location")
    alerts, recommendations = reconcile_reorder_alerts(organization)
    alerts_by_rule = {alert.rule_id: alert for alert in alerts}
    for item in recommendations:
        item["alert"] = alerts_by_rule.get(item["rule"].pk)
        item["suggestion_token"] = signing.dumps({
            "organization": organization.pk,
            "rule": item["rule"].pk,
            "product": item["rule"].product_id,
            "location": item["rule"].location_id,
            "quantity": format(item["suggested_quantity"], "f"),
            "position": format(item["inventory_position"], "f"),
        }, salt="stocksystem.reorder-suggestion", compress=True)
    return render(request, "inventory/reorder_list.html", {
        "rules": rules,
        "recommendations": recommendations,
        "can_manage_rules": request.membership.role in ("owner", "admin", "manager"),
        "can_ack_alerts": request.membership.role in STOCK_ROLES,
        "alerts": alerts,
    })


@membership_required(STOCK_ROLES)
@require_POST
def reorder_alert_acknowledge(request, alert_id):
    from .alerts import acknowledge_reorder_alert
    try:
        acknowledge_reorder_alert(organization=request.membership.organization, actor=request.user, alert_id=alert_id)
    except StockError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Replenishment alert acknowledged. It will reopen if stock recovers and later drops again.")
    return redirect("reorder_list")

@membership_required(("owner", "admin", "manager"))
@require_http_methods(["GET", "POST"])
def reorder_rule_create(request):
    from .forms import ReorderRuleForm
    from .models import ReorderRule
    from django.db import IntegrityError
    organization = request.membership.organization
    form = ReorderRuleForm(request.POST or None, organization=organization)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except IntegrityError:
            form.add_error(None, "A reorder rule already exists for this product and location. Edit the existing rule instead.")
        else:
            messages.success(request, "Reorder rule saved. Suggestions update from current stock and approved purchase orders.")
            return redirect("reorder_list")
    return render(request, "inventory/reorder_rule_form.html", {"form": form, "heading": "Add reorder rule"})

@membership_required(("owner", "admin", "manager"))
@require_http_methods(["GET", "POST"])
def reorder_rule_edit(request, rule_id):
    from .forms import ReorderRuleForm
    from .models import ReorderRule
    organization = request.membership.organization
    rule = get_object_or_404(ReorderRule, organization=organization, pk=rule_id)
    form = ReorderRuleForm(request.POST or None, instance=rule, organization=organization)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except IntegrityError:
            form.add_error(None, "A reorder rule already exists for this product and location.")
        else:
            messages.success(request, "Reorder rule updated.")
            return redirect("reorder_list")
    return render(request, "inventory/reorder_rule_form.html", {"form": form, "heading": "Edit reorder rule", "rule": rule})

@membership_required()
def stocktake_list(request):
    from .models import Stocktake
    rows = Stocktake.objects.filter(organization=request.membership.organization).select_related("location", "created_by")[:100]
    return render(request, "inventory/stocktake_list.html", {"stocktakes": rows, "can_manage": request.membership.role in ("owner", "admin", "manager")})

@membership_required(STOCK_ROLES)
@require_http_methods(["GET", "POST"])
def stocktake_create(request):
    from .forms import StocktakeStartForm
    from .stocktakes import create_stocktake, StockError
    organization = request.membership.organization
    form = StocktakeStartForm(request.POST or None, organization=organization)
    if request.method == "POST" and form.is_valid():
        try:
            stocktake = create_stocktake(organization=organization, actor=request.user, location_id=form.cleaned_data["location"].pk)
        except StockError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Stocktake started. Record physical counts, then ask a manager to post the differences.")
            return redirect("stocktake_detail", stocktake_id=stocktake.pk)
    return render(request, "inventory/stocktake_start.html", {"form": form})

@membership_required()
@require_http_methods(["GET", "POST"])
def stocktake_detail(request, stocktake_id):
    from .models import Stocktake, StocktakeLine
    from .stocktakes import StockError, record_stocktake_count, record_stocktake_counts, post_stocktake, cancel_stocktake, restart_stocktake
    organization = request.membership.organization
    focus_line_id = None
    stocktake = get_object_or_404(Stocktake.objects.select_related("location"), organization=organization, pk=stocktake_id)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save_counts":
            counts = {key[6:]: value for key, value in request.POST.items() if key.startswith("count_") and value.strip()}
            try:
                saved = record_stocktake_counts(organization=organization, actor=request.user, stocktake_id=stocktake.pk, raw_counts=counts)
            except StockError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, f"Saved {saved} product count{'s' if saved != 1 else ''}.")
                return redirect("stocktake_detail", stocktake_id=stocktake.pk)
        elif action == "count":
            from .forms import StocktakeCountForm
            raw_line_id = request.POST.get("line_id", "")
            try:
                if not raw_line_id.isascii() or not raw_line_id.isdecimal() or len(raw_line_id) > 19 or not 1 <= int(raw_line_id) <= 9223372036854775807:
                    raise ValueError
                line_id = int(raw_line_id)
            except ValueError:
                messages.error(request, "Choose a valid product line before saving a count.")
                return redirect("stocktake_detail", stocktake_id=stocktake.pk)
            line = get_object_or_404(StocktakeLine, stocktake=stocktake, pk=line_id)
            form = StocktakeCountForm(request.POST, instance=line)
            if form.is_valid():
                try:
                    record_stocktake_count(organization=organization, actor=request.user, line_id=line.pk, raw_quantity=form.cleaned_data["counted_quantity"])
                except StockError as error:
                    messages.error(request, str(error))
                else:
                    messages.success(request, "Count saved.")
                    return redirect("stocktake_detail", stocktake_id=stocktake.pk)
            else:
                messages.error(request, "Enter a valid non-negative count with up to three decimal places.")
        elif action == "post":
            try:
                post_stocktake(organization=organization, actor=request.user, stocktake_id=stocktake.pk)
            except StockError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, "Stocktake posted to the audited stock ledger.")
                return redirect("stocktake_detail", stocktake_id=stocktake.pk)
        elif action == "cancel":
            try:
                cancel_stocktake(organization=organization, actor=request.user, stocktake_id=stocktake.pk)
            except StockError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, "Stocktake cancelled. No stock was changed.")
                return redirect("stocktake_detail", stocktake_id=stocktake.pk)
        elif action == "restart":
            try:
                restarted = restart_stocktake(organization=organization, actor=request.user, stocktake_id=stocktake.pk)
            except StockError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, "The old count was saved as cancelled and a fresh stocktake snapshot is ready.")
                return redirect("stocktake_detail", stocktake_id=restarted.pk)
        elif action == "scan_lookup":
            if request.membership.role not in ("owner", "admin", "manager", "staff"):
                messages.error(request, "An active stock operator membership is required to count stock.")
            else:
                scan_code = "".join(request.POST.get("scan_code", "").split()).upper()
                product_code = ProductCode.objects.filter(
                    organization=organization, code=scan_code,
                    product__organization=organization, product__is_archived=False,
                ).select_related("product").first() if scan_code else None
                line = StocktakeLine.objects.filter(stocktake=stocktake, product_id=getattr(product_code, "product_id", None)).first()
                if product_code is None:
                    messages.error(request, "No active product has that code in this workspace.")
                elif line is None:
                    messages.error(request, "This product is not part of the current stocktake.")
                elif stocktake.status != Stocktake.Status.OPEN:
                    messages.error(request, "Only open stocktakes can be counted.")
                else:
                    focus_line_id = line.pk
                    messages.success(request, f"{line.product.name} found. Enter the physical quantity and save the count.")
        elif action == "import_worksheet":
            uploaded=request.FILES.get("worksheet")
            if uploaded is None:
                messages.error(request,"Choose a completed stocktake CSV worksheet first.")
            elif uploaded.size>5*1024*1024:
                messages.error(request,"Stocktake worksheets can be no larger than 5 MB.")
            else:
                from .stocktake_csv import record_stocktake_csv_counts
                try:
                    saved=record_stocktake_csv_counts(organization=organization,actor=request.user,stocktake_id=stocktake.pk,content=uploaded.read())
                except StockError as error:
                    messages.error(request,str(error))
                else:
                    messages.success(request,f"Imported {saved} physical count{'s' if saved!=1 else ''}. Blank worksheet rows were left unchanged.")
                    return redirect("stocktake_detail",stocktake_id=stocktake.pk)
    lines = list(StocktakeLine.objects.filter(stocktake=stocktake).select_related("product").order_by("product__name"))
    counted = sum(line.counted_quantity is not None for line in lines)
    current_balances = dict(StockBalance.objects.filter(organization=organization, location=stocktake.location).values_list("product_id", "on_hand"))
    latest_movement_ids = dict(StockMovement.objects.filter(
        organization=organization, location=stocktake.location,
        product_id__in=[line.product_id for line in lines],
    ).values("product_id").annotate(latest_id=Max("pk")).values_list("product_id", "latest_id"))
    stale = any(
        latest_movement_ids.get(line.product_id, 0) > line.movement_watermark
        or current_balances.get(line.product_id, 0) != line.expected_quantity
        or line.product.is_archived
        for line in lines
    )
    for line in lines:
        line.variance = line.counted_quantity - line.expected_quantity if line.counted_quantity is not None else None
    return render(request, "inventory/stocktake_detail.html", {
        "stocktake": stocktake,
        "lines": lines,
        "counted": counted,
        "can_count": request.membership.role in ("owner", "admin", "manager", "staff"),
        "can_post": request.membership.role in ("owner", "admin", "manager"),
        "stale": stale,
        "focus_line_id": focus_line_id,
    })

@membership_required()
@require_http_methods(["GET"])
def stocktake_worksheet_export(request,stocktake_id):
    stocktake=get_object_or_404(Stocktake,organization=request.membership.organization,pk=stocktake_id,status=Stocktake.Status.OPEN)
    from .stocktake_csv import stocktake_worksheet_csv
    response=HttpResponse(stocktake_worksheet_csv(organization=request.membership.organization,stocktake=stocktake),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="stocktake-{stocktake.pk}-worksheet.csv"'
    response["Cache-Control"]="private, no-store"
    response["X-Content-Type-Options"]="nosniff"
    return response
