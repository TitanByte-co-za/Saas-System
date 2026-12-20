from django.db import IntegrityError, transaction
from accounts.models import Membership
from .codes import generate_code, validate_code
from .models import Product, ProductCode

class CodeConflict(Exception):
    pass

def _require_catalog_manager(organization, actor):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise PermissionError("An active catalog manager membership is required.")

@transaction.atomic
def create_product(*, organization, actor, category, name, existing_code="", alternate_codes=(), unit="each", description=""):
    _require_catalog_manager(organization, actor)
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
    if product.organization_id != organization.id or category.organization_id != organization.id:
        raise ValueError("Product and category must belong to this organization.")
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
    product.unit = unit.strip() or "each"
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
