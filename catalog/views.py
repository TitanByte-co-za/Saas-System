from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
import segno
from accounts.services import WRITE_ROLES, membership_required
from inventory.services import stock_availability_queryset
from .forms import BulkProductEditForm, CategoryForm, LocationForm, ProductEditForm, ProductForm
from .models import Category, Product, StockLocation
from .services import CodeConflict, create_product, search_products, update_product

@membership_required()
@never_cache
@require_GET
def product_search(request):
    """Quick tenant-scoped lookup by product name, primary code, or alias."""
    organization=request.membership.organization
    query=request.GET.get("q","")[:120]
    products=list(search_products(organization=organization,query=query,include_archived=False).order_by("name","pk")[:20]) if query.strip() else []
    balances_by_product={}
    supplier_matches_by_product={}
    if products:
        for balance in stock_availability_queryset(organization).filter(product_id__in=[item.pk for item in products]).select_related("product","location").order_by("product__name","location__name"):
            balances_by_product.setdefault(balance.product_id,[]).append(balance)
        from commerce.models import Party, SupplierProductCode
        code_query="".join(query.split()).upper()
        for item in SupplierProductCode.objects.filter(organization=organization,supplier__organization=organization,
                supplier__kind=Party.Kind.SUPPLIER,product_id__in=[product.pk for product in products],code=code_query).select_related("supplier"):
            supplier_matches_by_product.setdefault(item.product_id,[]).append(item)
    results=[{"product":product,"balances":balances_by_product.get(product.pk,[]),
        "supplier_codes":supplier_matches_by_product.get(product.pk,[])} for product in products]
    response=render(request,"catalog/product_search.html",{
        "query":query,"results":results,
    })
    response["Cache-Control"]="private, no-store"
    return response

@membership_required()
def product_list(request):
    include_archived = request.GET.get("archived") == "1"
    query = request.GET.get("q", "")[:120]
    page = Paginator(search_products(organization=request.membership.organization, query=query, include_archived=include_archived), 50).get_page(request.GET.get("page"))
    products=list(page.object_list)
    stock_by_product={}
    supplier_matches_by_product={}
    if products:
        summaries=stock_availability_queryset(request.membership.organization).filter(
            product_id__in=[product.pk for product in products]).values("product_id").annotate(
                on_hand_total=Sum("on_hand"),reserved_total=Sum("reserved"),available_total=Sum("available"))
        stock_by_product={item["product_id"]:item for item in summaries}
        if query:
            from commerce.models import Party, SupplierProductCode
            code_query="".join(query.split()).upper()
            for item in SupplierProductCode.objects.filter(organization=request.membership.organization,
                    supplier__organization=request.membership.organization,supplier__kind=Party.Kind.SUPPLIER,
                    product_id__in=[product.pk for product in products],code=code_query).select_related("supplier"):
                supplier_matches_by_product.setdefault(item.product_id,[]).append(item)
    for product in products:
        product.stock_summary=stock_by_product.get(product.pk)
        product.supplier_code_matches=supplier_matches_by_product.get(product.pk,[])
    return render(request, "catalog/product_list.html", {"products": page, "page_obj": page, "previous_url": _page_url(request, page, "previous"), "next_url": _page_url(request, page, "next"), "query": query, "include_archived": include_archived, "can_edit": request.membership.role in WRITE_ROLES})

@membership_required()
def product_label_select(request):
    """Choose up to 50 active tenant products for a printable label sheet."""
    query=request.GET.get("q","")[:120]
    page=Paginator(search_products(organization=request.membership.organization,query=query,include_archived=False),50).get_page(request.GET.get("page"))
    return render(request,"catalog/product_label_select.html",{
        "products":page,"page_obj":page,"query":query,
        "previous_url":_page_url(request,page,"previous"),"next_url":_page_url(request,page,"next"),
    })

@membership_required()
@never_cache
@require_GET
def product_labels(request):
    """Render tenant-scoped active-product labels without changing application data."""
    raw_ids=request.GET.getlist("product")
    if not raw_ids or len(raw_ids)>50 or any(not value.isdecimal() or len(value)>12 for value in raw_ids):
        raise Http404
    product_ids=list(dict.fromkeys(int(value) for value in raw_ids))
    organization=request.membership.organization
    products=list(Product.objects.filter(organization=organization,is_archived=False,pk__in=product_ids).order_by("pk"))
    if len(products)!=len(product_ids):
        raise Http404
    labels=[]
    for product in products:
        qr=segno.make_qr(product.primary_code, error="m")
        labels.append({"product":product,"qr_data_uri":qr.svg_data_uri(scale=4,border=2)})
    response=render(request,"catalog/product_labels.html",{"labels":labels})
    response["Cache-Control"]="private, no-store"
    return response

@membership_required(WRITE_ROLES)
@require_POST
def product_bulk_edit(request):
    from django.db import transaction
    organization=request.membership.organization
    form=BulkProductEditForm(request.POST,organization=organization)
    if form.is_valid():
        selected_ids=list(form.cleaned_data["products"].values_list("pk",flat=True))
        with transaction.atomic():
            products=list(Product.objects.select_for_update().filter(organization=organization,is_archived=False,pk__in=selected_ids).order_by("pk"))
            if len(products)!=len(selected_ids):
                form.add_error("products","One or more selected products are no longer active in this workspace. Refresh and try again.")
            elif form.cleaned_data["unit"] and any(product.unit!=form.cleaned_data["unit"] for product in products):
                from .services import products_with_quantity_history
                used=products_with_quantity_history(product.pk for product in products if product.unit!=form.cleaned_data["unit"])
                if used:
                    form.add_error("unit","One or more selected products already have stock or commercial quantity history. Keep the current unit or create a new product; existing quantities cannot be converted safely.")
                else:
                    for product in products:
                        if form.cleaned_data["category"]:
                            product.category=form.cleaned_data["category"]
                        if form.cleaned_data["unit"]:
                            product.unit=form.cleaned_data["unit"]
                        product.save(update_fields=("category","unit","updated_at"))
                    messages.success(request,f"Updated {len(products)} product{'s' if len(products)!=1 else ''}. Stock codes and balances were not changed.")
                    return redirect("product_list")
            else:
                for product in products:
                    if form.cleaned_data["category"]:
                        product.category=form.cleaned_data["category"]
                    if form.cleaned_data["unit"]:
                        product.unit=form.cleaned_data["unit"]
                    product.save(update_fields=("category","unit","updated_at"))
                messages.success(request,f"Updated {len(products)} product{'s' if len(products)!=1 else ''}. Stock codes and balances were not changed.")
                return redirect("product_list")
    selected=list(form.cleaned_data.get("products",[]))
    return render(request,"catalog/product_bulk_edit.html",{"form":form,"selected_products":selected})

def _page_url(request, page, direction):
    if direction == "previous" and not page.has_previous():
        return ""
    if direction == "next" and not page.has_next():
        return ""
    params = request.GET.copy()
    params["page"] = page.previous_page_number() if direction == "previous" else page.next_page_number()
    return f"{request.path}?{params.urlencode()}"

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def category_create(request):
    form = CategoryForm(request.POST or None, initial={"name":request.GET.get("name","")[:100]} if request.method=="GET" else None)
    if request.method == "POST" and form.is_valid():
        category = form.save(commit=False)
        category.organization = request.membership.organization
        try:
            category.save()
        except IntegrityError:
            form.add_error(None, "A category with that name or code prefix already exists.")
        else:
            messages.success(request, "Category created.")
            return redirect("product_list")
    return render(request, "catalog/category_form.html", {"form": form})

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def product_create(request):
    form = ProductForm(request.POST or None, organization=request.membership.organization)
    from commerce.forms import ProductSupplierPreferenceForm
    supplier_form = ProductSupplierPreferenceForm(request.POST or None, organization=request.membership.organization)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        supplier_valid = supplier_form.is_valid()
        if not supplier_valid:
            return render(request, "catalog/product_form.html", {"form": form, "supplier_form": supplier_form})
        try:
            from django.db import transaction
            from commerce.sourcing import set_preferred_supplier
            with transaction.atomic():
                product = create_product(organization=request.membership.organization, actor=request.user, category=data["category"], name=data["name"], existing_code=data["existing_code"], alternate_codes=data["alternate_codes"], unit=data["unit"], description=data["description"])
                set_preferred_supplier(product=product,supplier=supplier_form.cleaned_data["preferred_supplier"],organization=request.membership.organization)
        except (CodeConflict, IntegrityError, ValueError, ValidationError) as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, f"{product.name} created with code {product.primary_code}.")
            return redirect("product_list")
    return render(request, "catalog/product_form.html", {"form": form, "supplier_form": supplier_form})

@membership_required()
def product_detail(request, product_id):
    from django.db.models import Prefetch
    from commerce.models import Party, SupplierProductCode
    organization = request.membership.organization
    supplier_codes=SupplierProductCode.objects.filter(organization=organization,
        supplier__organization=organization,supplier__kind=Party.Kind.SUPPLIER).select_related("supplier")
    product = get_object_or_404(Product.objects.filter(organization=organization).prefetch_related(
        "codes",Prefetch("supplier_codes",queryset=supplier_codes)), pk=product_id)
    balances = stock_availability_queryset(organization).filter(product=product).select_related("location").order_by("location__name")
    from commerce.forms import ProductSupplierCodeForm
    can_edit=request.membership.role in WRITE_ROLES
    form=ProductSupplierCodeForm(organization=organization) if can_edit and not product.is_archived else None
    return render(request, "catalog/product_detail.html", {"product": product, "balances": balances,"supplier_code_form":form,"can_edit":can_edit})

@membership_required(WRITE_ROLES)
@require_POST
def product_supplier_code_add(request,product_id):
    from django.db import IntegrityError
    from commerce.forms import ProductSupplierCodeForm
    from commerce.sourcing import add_supplier_product_code
    organization=request.membership.organization
    product=get_object_or_404(Product,organization=organization,pk=product_id,is_archived=False)
    form=ProductSupplierCodeForm(request.POST,organization=organization)
    if form.is_valid():
        try:
            entry=add_supplier_product_code(organization=organization,product_id=product.pk,
                actor=request.user,supplier_id=form.cleaned_data["supplier"].pk,code=form.cleaned_data["code"])
        except (ValidationError,IntegrityError) as error:
            form.add_error(None,str(error))
        else:
            messages.success(request,f"Supplier code {entry.code} added for {entry.supplier.name}.")
            return redirect("product_detail",product_id=product.pk)
    from django.db.models import Prefetch
    from commerce.models import Party, SupplierProductCode
    supplier_codes=SupplierProductCode.objects.filter(organization=organization,
        supplier__organization=organization,supplier__kind=Party.Kind.SUPPLIER).select_related("supplier")
    product=Product.objects.filter(organization=organization).prefetch_related(
        "codes",Prefetch("supplier_codes",queryset=supplier_codes)).get(pk=product.pk)
    balances=stock_availability_queryset(organization).filter(product=product).select_related("location").order_by("location__name")
    return render(request,"catalog/product_detail.html",{"product":product,"balances":balances,"supplier_code_form":form,"can_edit":True})

@membership_required(WRITE_ROLES)
@require_POST
def product_supplier_code_delete(request,product_id,code_id):
    from commerce.models import Party, SupplierProductCode
    from commerce.sourcing import delete_supplier_product_code
    organization=request.membership.organization
    entry=get_object_or_404(SupplierProductCode.objects.filter(organization=organization,
        product__organization=organization,supplier__organization=organization,supplier__kind=Party.Kind.SUPPLIER),
        product_id=product_id,pk=code_id)
    try:
        delete_supplier_product_code(organization=organization,actor=request.user,product_id=product_id,code_id=entry.pk)
    except ValidationError as error:
        raise Http404 from error
    messages.success(request,"Supplier product code removed.")
    return redirect("product_detail",product_id=product_id)

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def product_edit(request, product_id):
    organization = request.membership.organization
    product = get_object_or_404(Product.objects.filter(organization=organization).prefetch_related("codes"), pk=product_id)
    form = ProductEditForm(request.POST or None, organization=organization, product=product)
    from commerce.forms import ProductSupplierPreferenceForm
    supplier_form = ProductSupplierPreferenceForm(request.POST or None, organization=organization, product=product)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        if not supplier_form.is_valid():
            return render(request, "catalog/product_edit.html", {"form": form, "supplier_form": supplier_form, "product": product})
        try:
            from django.db import transaction
            from commerce.sourcing import set_preferred_supplier
            with transaction.atomic():
                supplier=supplier_form.cleaned_data["preferred_supplier"]
                set_preferred_supplier(product=product,supplier=supplier,organization=organization)
                # Sourcing locks suppliers before the product. Keep that order
                # when updating catalogue fields in the same transaction.
                update_product(organization=organization, actor=request.user, product=product, category=data["category"], name=data["name"], alternate_codes=data["alternate_codes"], unit=data["unit"], description=data["description"])
        except (CodeConflict, IntegrityError, ValueError, ValidationError) as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Product details saved. Its primary code remains unchanged.")
            return redirect("product_detail", product_id=product.pk)
    return render(request, "catalog/product_edit.html", {"form": form, "supplier_form": supplier_form, "product": product})

@membership_required(WRITE_ROLES)
@require_POST
def product_archive(request, product_id):
    product = get_object_or_404(Product, organization=request.membership.organization, pk=product_id)
    product.is_archived = True
    product.save(update_fields=("is_archived", "updated_at"))
    messages.success(request, "Product archived. Its codes and history remain available.")
    return redirect("product_list")

@membership_required(WRITE_ROLES)
@require_POST
def product_restore(request, product_id):
    product = get_object_or_404(Product, organization=request.membership.organization, pk=product_id)
    product.is_archived = False
    product.save(update_fields=("is_archived", "updated_at"))
    messages.success(request, "Product restored to the active catalogue.")
    return redirect("product_detail", product_id=product.pk)

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def location_create(request):
    suggested_code=request.GET.get("code","")[:24] if request.method=="GET" else ""
    form = LocationForm(request.POST or None, initial={"name":suggested_code,"code":suggested_code} if suggested_code else None)
    if request.method == "POST" and form.is_valid():
        location = form.save(commit=False)
        location.organization = request.membership.organization
        try:
            location.save()
        except IntegrityError:
            form.add_error(None, "A location with that code already exists.")
        else:
            messages.success(request, "Stock location created.")
            return redirect("location_list")
    return render(request, "catalog/location_form.html", {"form": form})

@membership_required()
def location_list(request):
    locations = StockLocation.objects.filter(organization=request.membership.organization, is_active=True)
    return render(request, "catalog/location_list.html", {"locations": locations})
