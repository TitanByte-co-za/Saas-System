from django.core.exceptions import ValidationError
from catalog.models import Product
from .models import Party, ProductSupplierPreference


def set_preferred_supplier(*, product, supplier, organization):
    """Set or clear a product's supplier after locking the tenant supplier row."""
    if product.organization_id != organization.pk:
        raise ValidationError("Product must belong to the current organization.")
    product = Product.objects.select_for_update().get(pk=product.pk, organization=organization)
    if supplier is None:
        ProductSupplierPreference.objects.filter(product=product).delete()
        return
    active_supplier = Party.objects.select_for_update().filter(
        pk=supplier.pk, organization=organization, kind=Party.Kind.SUPPLIER, is_archived=False,
    ).first()
    if not active_supplier:
        raise ValidationError("Choose an active supplier in the product's organization.")
    preference = ProductSupplierPreference.objects.select_for_update().filter(product=product).first()
    if preference is None:
        preference = ProductSupplierPreference(product=product, supplier=active_supplier)
    else:
        preference.supplier = active_supplier
    preference.full_clean()
    preference.save()
