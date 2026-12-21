import csv
from decimal import Decimal

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.db.models import Q
from django.utils.text import slugify
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from accounts.services import WRITE_ROLES, membership_required
from catalog.models import Product
from .models import SupplierOfferObservation
from .supplier_offer_forms import SupplierOfferObservationForm
from .supplier_offer_services import SupplierOfferError, record_supplier_offer


class _CsvEcho:
    def write(self,value):
        return value


MAX_VISIBLE_OFFERS_PER_GROUP=100


def _offer_queryset(organization,*,product_id="",currency=""):
    rows=SupplierOfferObservation.objects.filter(
        organization=organization,product__organization=organization,
        supplier__organization=organization,supplier__kind="supplier",
    ).select_related("product","supplier","created_by")
    if product_id:
        rows=rows.filter(product_id=product_id)
    if currency:
        rows=rows.filter(currency_code=currency)
    return rows.order_by("product__name","product_id","currency_code","quantity_threshold",
        "unit_price_amount","-observed_at","-pk")


@membership_required()
@never_cache
@require_GET
def supplier_offer_list(request):
    organization=request.membership.organization
    product_id=(request.GET.get("product") or "").strip()
    if not product_id.isascii() or not product_id.isdecimal() or len(product_id)>19:
        product_id=""
    else:
        product_id=Product.objects.filter(organization=organization,pk=product_id).values_list("pk",flat=True).first() or ""
    currency=(request.GET.get("currency") or "").strip().upper()
    if len(currency)!=3 or not currency.isascii() or not currency.isalpha():
        currency=""
    base_rows=_offer_queryset(organization,product_id=product_id,currency=currency).order_by()
    group_keys=base_rows.values("product_id","currency_code","product__name").distinct().order_by(
        "product__name","product_id","currency_code")
    page=Paginator(group_keys,30).get_page(request.GET.get("page"))
    selected_pairs=[(item["product_id"],item["currency_code"]) for item in page.object_list]
    if selected_pairs:
        # Bound memory even when one product/currency history has accumulated for years.
        # The CSV export remains the complete streaming history; this screen shows the
        # most useful first 100 under its stable comparison ordering per group.
        groups=[]
        for product_key,currency_key in selected_pairs:
            group_rows=list(base_rows.filter(product_id=product_key,currency_code=currency_key)
                .select_related("product","supplier","created_by").order_by(
                    "quantity_threshold","unit_price_amount","-observed_at","-pk")[:MAX_VISIBLE_OFFERS_PER_GROUP+1])
            group=group_rows[:MAX_VISIBLE_OFFERS_PER_GROUP]
            if group:
                groups.append({"product":group[0].product,"currency_code":currency_key,"offers":group,
                    "has_more":len(group_rows)>MAX_VISIBLE_OFFERS_PER_GROUP})
    else:
        groups=[]
    previous_url=next_url=""
    for direction in ("previous","next"):
        if (direction=="previous" and not page.has_previous()) or (direction=="next" and not page.has_next()):
            continue
        params=request.GET.copy()
        params["page"]=page.previous_page_number() if direction=="previous" else page.next_page_number()
        if direction=="previous": previous_url=f"{request.path}?{params.urlencode()}"
        else: next_url=f"{request.path}?{params.urlencode()}"
    products=Product.objects.filter(organization=organization).order_by("name","pk")
    return render(request,"commerce/supplier_offer_list.html",{
        "groups":groups,"page_obj":page,"products":products,
        "product_filter":str(product_id or ""),"currency_filter":currency,
        "previous_url":previous_url,"next_url":next_url,
    })


@membership_required(WRITE_ROLES)
@never_cache
@require_http_methods(["GET","POST"])
def supplier_offer_create(request):
    organization=request.membership.organization
    initial_product=None
    raw_product=(request.POST.get("product") if request.method=="POST" else request.GET.get("product")) or ""
    if raw_product.isascii() and raw_product.isdecimal() and len(raw_product)<=19:
        initial_product=Product.objects.filter(organization=organization,is_archived=False,pk=raw_product).first()
    form=SupplierOfferObservationForm(request.POST or None,organization=organization,initial_product=initial_product)
    if request.method=="POST" and form.is_valid():
        data=form.cleaned_data
        try:
            offer=record_supplier_offer(organization=organization,actor=request.user,
                supplier_id=data["supplier"].pk,product_id=data["product"].pk,
                evidence_type=data["evidence_type"],unit_price_amount=data["unit_price_amount"],
                currency_code=data["currency_code"],quantity_threshold=data["quantity_threshold"],
                unit_snapshot=data["unit_snapshot"],availability=data["availability"],
                provenance=data["provenance"],valid_until=data["valid_until"])
        except SupplierOfferError as error:
            form.add_error(None,str(error))
        else:
            messages.success(request,f"Supplier offer observation recorded for {offer.product.name}. Previous observations were kept.")
            from urllib.parse import urlencode
            return redirect(f"{reverse('supplier_offer_list')}?{urlencode({'product':offer.product_id,'currency':offer.currency_code})}")
    return render(request,"commerce/supplier_offer_form.html",{"form":form})


@membership_required()
@require_GET
def supplier_offer_export(request):
    organization=request.membership.organization
    rows=_offer_queryset(organization)
    writer=csv.writer(_CsvEcho())
    def output():
        from imports.services import csv_safe
        yield writer.writerow(("product_code","product_name","product_unit","supplier","evidence_type",
            "unit_price_amount","currency_code_user_supplied","minimum_quantity","availability_label","provenance",
            "observed_at","valid_until","comparison_status","recorded_by"))
        for offer in rows.iterator(chunk_size=500):
            values=(offer.product.primary_code,offer.product.name,offer.unit_snapshot,offer.supplier.name,
                offer.get_evidence_type_display(),offer.unit_price_amount,offer.currency_code,offer.quantity_threshold,
                offer.get_availability_display(),offer.provenance,offer.observed_at.isoformat(),
                offer.valid_until.isoformat() if offer.valid_until else "",offer.comparison_status,
                offer.created_by.get_full_name() or offer.created_by.username)
            yield writer.writerow([value if isinstance(value,(int,Decimal)) else csv_safe(value) for value in values])
    response=StreamingHttpResponse(output(),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="{slugify(organization.name) or "workspace"}-supplier-offers.csv"'
    response["Cache-Control"]="private, no-store"
    response["X-Content-Type-Options"]="nosniff"
    return response
