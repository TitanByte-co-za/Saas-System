from django.core.exceptions import ValidationError
from django.db import transaction
from accounts.models import Membership
from catalog.codes import validate_code
from catalog.models import Product
from .models import Party, ProductSupplierPreference, SupplierProductCode


def set_preferred_supplier(*, product, supplier, organization):
    """Set or clear a product's supplier using supplier-before-product lock order."""
    if product.organization_id != organization.pk:
        raise ValidationError("Product must belong to the current organization.")
    if supplier is None:
        product = Product.objects.select_for_update().get(pk=product.pk, organization=organization)
        ProductSupplierPreference.objects.filter(product=product).delete()
        return
    active_supplier = Party.objects.select_for_update().filter(
        pk=supplier.pk, organization=organization, kind=Party.Kind.SUPPLIER, is_archived=False,
    ).first()
    if not active_supplier:
        raise ValidationError("Choose an active supplier in the product's organization.")
    product = Product.objects.select_for_update().filter(pk=product.pk, organization=organization).first()
    if product is None:
        raise ValidationError("Choose a product in this organization.")
    preference = ProductSupplierPreference.objects.select_for_update().filter(product=product).first()
    if preference is None:
        preference = ProductSupplierPreference(product=product, supplier=active_supplier)
    else:
        preference.supplier = active_supplier
    preference.full_clean()
    preference.save()


@transaction.atomic
def add_supplier_product_code(*,organization,actor,product_id,supplier_id,code):
    """Add a normalized supplier item number after locking supplier, then product."""
    if not Membership.objects.filter(organization=organization,user=actor,is_active=True,
        role__in=(Membership.Role.OWNER,Membership.Role.ADMIN,Membership.Role.MANAGER)).exists():
        raise ValidationError("An active catalog manager membership is required.")
    try:
        normalized=validate_code(code)
    except ValueError as error:
        raise ValidationError({"code":str(error)}) from error
    supplier=Party.objects.select_for_update().filter(organization=organization,pk=supplier_id,
        kind=Party.Kind.SUPPLIER,is_archived=False).first()
    if supplier is None:
        raise ValidationError({"supplier":"Choose an active supplier in this workspace."})
    product=Product.objects.select_for_update().filter(organization=organization,pk=product_id,is_archived=False).first()
    if product is None:
        raise ValidationError({"product":"Choose an active product in this workspace."})
    entry=SupplierProductCode(organization=organization,supplier=supplier,product=product,code=normalized)
    entry.full_clean()
    entry.save()
    return entry


@transaction.atomic
def delete_supplier_product_code(*,organization,actor,product_id,code_id):
    """Delete one supplier code only when both it and its product belong to the tenant."""
    if not Membership.objects.filter(organization=organization,user=actor,is_active=True,
        role__in=(Membership.Role.OWNER,Membership.Role.ADMIN,Membership.Role.MANAGER)).exists():
        raise ValidationError("An active catalog manager membership is required.")
    entry=SupplierProductCode.objects.select_for_update(of=("self",)).filter(organization=organization,
        product_id=product_id,pk=code_id,product__organization=organization,
        supplier__organization=organization,supplier__kind=Party.Kind.SUPPLIER).first()
    if entry is None:
        raise ValidationError("Supplier product code was not found in this workspace.")
    entry.delete()
    return True


def supplier_product_for_purchase_scan(*,organization,supplier_id,code):
    """Resolve a supplier reference first for this PO, then a global exact code."""
    raw=code or ""
    if len(raw)>64:
        return None
    normalized="".join(raw.split()).upper()
    if not normalized:
        return None
    entry=SupplierProductCode.objects.filter(organization=organization,supplier_id=supplier_id,
        supplier__organization=organization,supplier__kind=Party.Kind.SUPPLIER,
        product__organization=organization,product__is_archived=False,code=normalized).select_related("product").first()
    if entry:
        return entry.product
    from catalog.models import ProductCode
    match=ProductCode.objects.filter(organization=organization,code=normalized,
        product__organization=organization,product__is_archived=False).select_related("product").first()
    return match.product if match else None
