from decimal import Decimal, InvalidOperation
import re

from django.db import transaction
from django.core.exceptions import ValidationError

from accounts.models import Membership
from catalog.models import Product
from catalog.services import lock_products_for_quantity_history

from .models import Party, SupplierOfferObservation


class SupplierOfferError(Exception):
    pass

MAX_OFFER_AMOUNT=Decimal("99999999999999.999999")
MAX_OFFER_THRESHOLD=Decimal("999999999999999.999")

@transaction.atomic
def record_supplier_offer(*, organization, actor, supplier_id, product_id,
                          evidence_type, unit_price_amount, currency_code,
                          quantity_threshold, unit_snapshot, availability,
                          provenance, valid_until=None):
    """Append one source-labelled observation without changing other records."""
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True,
        role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)).exists():
        raise SupplierOfferError("An active manager membership is required to record supplier offers.")
    try:
        amount=Decimal(unit_price_amount)
        threshold=Decimal(quantity_threshold)
    except (InvalidOperation,TypeError,ValueError,OverflowError) as error:
        raise SupplierOfferError("Enter valid unit price and quantity threshold amounts.") from error
    if not amount.is_finite() or amount<0 or amount>MAX_OFFER_AMOUNT or amount.as_tuple().exponent < -6:
        raise SupplierOfferError("Unit price must be a non-negative amount with up to six decimal places.")
    if not threshold.is_finite() or threshold<=0 or threshold>MAX_OFFER_THRESHOLD or threshold.as_tuple().exponent < -3:
        raise SupplierOfferError("Quantity threshold must be positive with up to three decimal places.")
    currency_code=(currency_code or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}",currency_code):
        raise SupplierOfferError("Enter a three-letter currency code.")

    # Match other supplier/catalogue writes: lock supplier, then product, so
    # archived or cross-tenant records cannot be raced into an observation.
    supplier=Party.objects.select_for_update().filter(pk=supplier_id,organization=organization,
        kind=Party.Kind.SUPPLIER,is_archived=False).first()
    if supplier is None:
        raise SupplierOfferError("Choose an active supplier in this workspace.")
    try:
        product=lock_products_for_quantity_history(organization=organization,product_ids=(product_id,)).get(int(product_id))
    except (ValueError,TypeError,OverflowError) as error:
        raise SupplierOfferError("Choose an active product in this workspace.") from error
    if product is None:
        raise SupplierOfferError("Choose an active product in this workspace.")
    if unit_snapshot!=product.unit:
        raise SupplierOfferError("This form is out of date because the product unit changed. Refresh and record the offer using the current unit.")
    if evidence_type not in SupplierOfferObservation.EvidenceType.values:
        raise SupplierOfferError("Choose a supported evidence type.")
    if availability not in SupplierOfferObservation.Availability.values:
        raise SupplierOfferError("Choose a supported supplier availability label.")

    observation=SupplierOfferObservation(
        organization=organization,supplier=supplier,product=product,evidence_type=evidence_type,
        unit_price_amount=amount,currency_code=currency_code,quantity_threshold=threshold,
        unit_snapshot=product.unit,availability=availability,provenance=(provenance or "").strip(),
        valid_until=valid_until,created_by=actor,
    )
    try:
        observation.save()
    except ValidationError as error:
        raise SupplierOfferError("The supplier offer could not be saved. Check its source and product details.") from error
    return observation
