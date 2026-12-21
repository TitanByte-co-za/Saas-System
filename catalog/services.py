from django.db import IntegrityError, transaction
from accounts.models import Membership
from .codes import generate_code, validate_code
from .models import Product, ProductCode

class CodeConflict(Exception):
    pass

def products_with_quantity_history(product_ids):
    """IDs whose existing stock/configuration/commercial quantities use the current unit."""
    from inventory.models import StockMovement, StockBalance, StockReservation, StocktakeLine, ReorderRule
    from commerce.models import QuoteLine, SalesOrderLine, PurchaseOrderLine
    ids=set(product_ids)
    if not ids:
        return set()
    sources=(
        StockMovement.objects.filter(product_id__in=ids),
        StockBalance.objects.filter(product_id__in=ids,on_hand__gt=0),
        StockReservation.objects.filter(product_id__in=ids),
        StocktakeLine.objects.filter(product_id__in=ids),
        ReorderRule.objects.filter(product_id__in=ids),
        QuoteLine.objects.filter(product_id__in=ids),
        SalesOrderLine.objects.filter(product_id__in=ids),
        PurchaseOrderLine.objects.filter(product_id__in=ids),
    )
    used=set()
    for source in sources:
        used.update(source.values_list("product_id",flat=True).distinct())
    return used

def product_has_quantity_history(product):
    pid=product.pk if hasattr(product,"pk") else product
    return pid in products_with_quantity_history((pid,))

def lock_products_for_quantity_history(*, organization, product_ids):
    """Serialize first quantity-history writes with product-unit edits.

    Call only inside an atomic transaction, before stock balances or dependent
    quantity rows are locked. Product IDs are acquired in ascending order so
    multi-product workflows share one lock order.
    """
    ids=sorted(set(product_ids))
    if not ids:
        return {}
    products=list(Product.objects.select_for_update(of=("self",)).filter(
        organization=organization,pk__in=ids,is_archived=False,
    ).order_by("pk"))
    if len(products)!=len(ids):
        raise ValueError("One or more products are unavailable in this organization.")
    return {product.pk:product for product in products}

def _require_catalog_manager(organization, actor):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise PermissionError("An active catalog manager membership is required.")

@transaction.atomic
def create_product(*, organization, actor, category, name, existing_code="", alternate_codes=(), unit="each", description=""):
    _require_catalog_manager(organization, actor)
    from billing.limits import enforce_usage_limit
    enforce_usage_limit(organization=organization,resource="products")
    if category.organization_id != organization.id:
        raise ValueError("Category does not belong to this organization.")
    primary = validate_code(existing_code) if existing_code else generate_code(organization, category, name)
    codes = [primary, *(validate_code(code) for code in alternate_codes)]
    if len(set(codes)) != len(codes):
        raise CodeConflict("A product cannot reuse one of its own codes.")
    product = Product.objects.create(organization=organization, category=category, name=name.strip(), unit=unit.strip() or "each", description=description.strip(), created_by=actor)
    try:
        ProductCode.objects.bulk_create([
            ProductCode(organization=organization, product=product, code=primary, is_primary=True, source="generated" if not existing_code else "existing"),
            *(ProductCode(organization=organization, product=product, code=code, is_primary=False, source="alternate") for code in codes[1:]),
        ])
    except IntegrityError as error:
        raise CodeConflict("A primary or alternate code is already in use in this organization.") from error
    return product

@transaction.atomic
def update_product(*, organization, actor, product, category, name, alternate_codes=(), unit="each", description=""):
    _require_catalog_manager(organization, actor)
    if getattr(product,"organization_id",None) != organization.id or category.organization_id != organization.id:
        raise ValueError("Product and category must belong to this organization.")
    product=Product.objects.select_for_update().filter(organization=organization,pk=product.pk).first()
    if product is None:
        raise ValueError("Product is unavailable in this organization.")
    new_unit=unit.strip() or "each"
    if new_unit!=product.unit and product_has_quantity_history(product):
        raise ValueError("This product already has stock or commercial quantity history. Create a new product to use another unit; existing quantities cannot be converted safely.")
    current = set(product.codes.values_list("code", flat=True))
    primary = product.codes.get(is_primary=True).code
    requested = {validate_code(code) for code in alternate_codes}
    if primary in requested:
        raise CodeConflict("The primary stock code cannot also be an alternate code.")
    added = requested - current
    if ProductCode.objects.filter(organization=organization, code__in=added).exclude(product=product).exists():
        raise CodeConflict("An alternate code is already assigned to another product.")
    product.category = category
    product.name = name.strip()
    product.unit = new_unit
    product.description = description.strip()
    product.save(update_fields=("category", "name", "unit", "description", "updated_at"))
    try:
        ProductCode.objects.bulk_create([ProductCode(organization=organization, product=product, code=code, source="alternate") for code in sorted(added)])
    except IntegrityError as error:
        raise CodeConflict("An alternate code is already assigned in this organization.") from error
    return product

def search_products(*, organization, query, include_archived=False):
    from django.db.models import Q
    from commerce.models import Party, SupplierProductCode
    qs = Product.objects.filter(organization=organization, is_archived=include_archived).select_related("category").prefetch_related("codes")
    query = query.strip()[:120]
    code_query = "".join(query.split()).upper()
    supplier_matches=SupplierProductCode.objects.filter(organization=organization,supplier__organization=organization,
        supplier__kind=Party.Kind.SUPPLIER,product__organization=organization,code=code_query).values("product_id") if code_query else ()
    return qs.filter(Q(name__icontains=query) | Q(codes__code__iexact=code_query) | Q(pk__in=supplier_matches)).distinct() if query else qs
