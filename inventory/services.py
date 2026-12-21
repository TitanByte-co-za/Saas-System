import hashlib
import json
from decimal import Decimal, InvalidOperation
from django.db import IntegrityError, transaction
from django.db.models import F, Sum, OuterRef, Subquery, DecimalField, Value
from django.db.models.functions import Coalesce
from accounts.models import Membership
from catalog.models import Product, StockLocation
from catalog.services import lock_products_for_quantity_history
from .models import StockBalance, StockMovement, StockReservation, StockTransaction

class StockError(Exception):
    pass
class InsufficientStock(StockError):
    pass
class IdempotencyConflict(StockError):
    pass
MAX_STOCK_QUANTITY = Decimal("999999999999999.999")

def stock_availability_queryset(organization):
    open_reservations = StockReservation.objects.filter(
        organization=OuterRef("organization"), product=OuterRef("product"), location=OuterRef("location")
    ).order_by().values("organization", "product", "location").annotate(
        total=Sum(F("quantity_reserved") - F("quantity_fulfilled") - F("quantity_released"))
    ).values("total")
    decimal_field=DecimalField(max_digits=18, decimal_places=3)
    return StockBalance.objects.filter(organization=organization).annotate(
        reserved=Coalesce(Subquery(open_reservations, output_field=decimal_field),Value(Decimal("0.000"),output_field=decimal_field))
    ).annotate(available=F("on_hand")-F("reserved"))

def _payload_fingerprint(kind, product, changes, reason):
    normalized = sorted((location.pk, format(Decimal(delta), "f")) for location, delta in changes)
    payload = {"kind": kind, "product": product.pk, "changes": normalized, "reason": reason.strip()}
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()

def apply_stock_transaction(*, organization, actor, product_id, kind, changes, reason, idempotency_key, expected_balances=None, expected_unit=None):
    """Apply signed per-location deltas atomically; tenant scope is never client supplied."""
    roles = [Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER, Membership.Role.STAFF]
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise StockError("An active stock operator membership is required.")
    try:
        product_id=int(product_id)
    except (TypeError,ValueError,OverflowError) as error:
        raise StockError("Product is unavailable in this organization.") from error
    if not reason.strip():
        raise StockError("A reason is required for every stock transaction.")
    if len(changes) not in (1, 2):
        raise StockError("A transaction must affect one location, or two for a transfer.")
    normalized = []
    for location, raw_delta in changes:
        if not isinstance(location, StockLocation) or location.organization_id != organization.id:
            raise StockError("Location is unavailable in this organization.")
        try: delta = Decimal(raw_delta)
        except (InvalidOperation, TypeError, ValueError): raise StockError("Quantity is invalid.")
        if not delta.is_finite() or delta == 0 or delta.as_tuple().exponent < -3 or abs(delta) > MAX_STOCK_QUANTITY:
            raise StockError("Quantity must be non-zero with at most three decimal places.")
        normalized.append((location, delta))
    if kind == StockTransaction.Kind.TRANSFER:
        if len(normalized) != 2 or sum((delta for _, delta in normalized), Decimal("0")) != 0 or normalized[0][1] >= 0:
            raise StockError("A transfer requires equal quantities out of one location and into another.")
        if normalized[0][0].pk == normalized[1][0].pk:
            raise StockError("A transfer must use two locations.")
    elif len(normalized) != 1:
        raise StockError("Only transfers may affect two locations.")
    elif kind == StockTransaction.Kind.RECEIVE and normalized[0][1] < 0:
        raise StockError("Received quantity must be positive.")
    elif kind == StockTransaction.Kind.ISSUE and normalized[0][1] > 0:
        raise StockError("Issued quantity must be negative.")
    if kind not in StockTransaction.Kind.values:
        raise StockError("Unknown stock transaction type.")
    fingerprint = None
    try:
        with transaction.atomic():
            try:
                product=lock_products_for_quantity_history(organization=organization,product_ids=(product_id,))[product_id]
            except ValueError as error:
                raise StockError("Product is unavailable in this organization.") from error
            if expected_unit is not None and product.unit != expected_unit:
                raise StockError("This form is out of date because the product's unit changed. Refresh the form and reselect the product before submitting.")
            fingerprint = _payload_fingerprint(kind, product, normalized, reason)
            existing = StockTransaction.objects.filter(organization=organization, idempotency_key=idempotency_key).first()
            if existing:
                if existing.request_fingerprint != fingerprint:
                    raise IdempotencyConflict("This request key was already used for a different transaction.")
                return existing, False
            record = StockTransaction.objects.create(organization=organization, idempotency_key=idempotency_key, request_fingerprint=fingerprint, kind=kind, reason=reason.strip(), created_by=actor)
            for location, delta in sorted(normalized, key=lambda item: item[0].pk):
                balance, _ = StockBalance.objects.get_or_create(organization=organization, product=product, location=location)
                balance = StockBalance.objects.select_for_update().get(pk=balance.pk)
                if expected_balances is not None:
                    expected = expected_balances.get(location.pk)
                    if expected is not None and balance.on_hand != expected:
                        raise StockError("Stock changed after it was checked. Refresh and try again.")
                next_amount = balance.on_hand + delta
                if next_amount < 0:
                    raise InsufficientStock("Not enough stock at this location.")
                if next_amount > MAX_STOCK_QUANTITY:
                    raise StockError("Resulting stock exceeds the supported quantity range.")
                if delta < 0:
                    reserved = StockReservation.objects.filter(organization=organization, product=product, location=location).aggregate(open_quantity=Sum(F("quantity_reserved") - F("quantity_fulfilled") - F("quantity_released")))["open_quantity"] or Decimal("0")
                    if next_amount < reserved:
                        raise InsufficientStock("Some stock is reserved for open customer orders.")
                balance.on_hand = next_amount
                balance.save(update_fields=("on_hand", "updated_at"))
                movement_kind = {
                    StockTransaction.Kind.RECEIVE: StockMovement.Kind.RECEIVE,
                    StockTransaction.Kind.ISSUE: StockMovement.Kind.ISSUE,
                    StockTransaction.Kind.ADJUST: StockMovement.Kind.ADJUST,
                }.get(kind)
                if kind == StockTransaction.Kind.TRANSFER:
                    movement_kind = StockMovement.Kind.TRANSFER_OUT if delta < 0 else StockMovement.Kind.TRANSFER_IN
                StockMovement.objects.create(transaction=record, organization=organization, product=product, location=location, quantity_delta=delta, kind=movement_kind)
            return record, True
    except IntegrityError:
        existing = StockTransaction.objects.filter(organization=organization, idempotency_key=idempotency_key).first()
        if existing is None:
            raise
        if existing.request_fingerprint != fingerprint:
            raise IdempotencyConflict("This request key was already used for a different transaction.")
        return existing, False

@transaction.atomic
def set_stock_count(*, organization, actor, product_id, location_id, counted_quantity,
                    expected_on_hand, reason, idempotency_key, expected_unit=None):
    """Reconcile one physical count against an explicitly observed balance."""
    roles=(Membership.Role.OWNER,Membership.Role.ADMIN,Membership.Role.MANAGER,Membership.Role.STAFF)
    if not Membership.objects.filter(organization=organization,user=actor,is_active=True,role__in=roles).exists():
        raise StockError("An active stock operator membership is required.")
    try:
        product_id=int(product_id)
    except (TypeError,ValueError,OverflowError) as error:
        raise StockError("Product or location is unavailable in this organization.") from error
    location=StockLocation.objects.filter(organization=organization,pk=location_id,is_active=True).first()
    try:
        product=lock_products_for_quantity_history(organization=organization,product_ids=(product_id,))[product_id]
    except ValueError as error:
        raise StockError("Product or location is unavailable in this organization.") from error
    if product is None or location is None:
        raise StockError("Product or location is unavailable in this organization.")
    if expected_unit is not None and product.unit != expected_unit:
        raise StockError("This form is out of date because the product's unit changed. Refresh the form and reselect the product before submitting.")
    if not reason.strip():
        raise StockError("A reason is required for every stock transaction.")
    try:
        target=Decimal(counted_quantity)
    except (InvalidOperation,TypeError,ValueError) as error:
        raise StockError("Counted quantity is invalid.") from error
    if not target.is_finite() or target<0 or target.as_tuple().exponent < -3 or target>MAX_STOCK_QUANTITY:
        raise StockError("Counted quantity must be zero or greater with at most three decimal places.")
    delta=target-expected_on_hand
    if delta:
        # Preserve transaction replay semantics by delegating non-zero requests
        # before calculating a new delta from a possibly changed balance.
        return apply_stock_transaction(organization=organization,actor=actor,product_id=product.pk,
            kind=StockTransaction.Kind.ADJUST,changes=[(location,delta)],reason=reason,
            idempotency_key=idempotency_key,expected_balances={location.pk:expected_on_hand})
    balance,_=StockBalance.objects.get_or_create(organization=organization,product=product,location=location)
    balance=StockBalance.objects.select_for_update().get(pk=balance.pk)
    if balance.on_hand!=expected_on_hand:
        raise StockError("Stock changed after this physical count was prepared. Refresh the count and try again.")
    return None,False

def reorder_recommendations(organization):
    """Return live, advisory stock replenishment suggestions for enabled rules.

    Inventory position is on-hand minus open reservations plus the unreceived
    balance of approved purchase orders. Draft POs are deliberately excluded.
    This function is read-only and never creates a PO or mutates stock.
    """
    from commerce.models import PurchaseOrder, PurchaseOrderLine
    from .models import ReorderRule

    decimal_field = DecimalField(max_digits=18, decimal_places=3)
    zero = Value(Decimal("0.000"), output_field=decimal_field)
    balance_value = StockBalance.objects.filter(
        organization=OuterRef("organization"),
        product=OuterRef("product"),
        location=OuterRef("location"),
    ).order_by().values("on_hand")[:1]
    open_reservations = StockReservation.objects.filter(
        organization=OuterRef("organization"),
        product=OuterRef("product"),
        location=OuterRef("location"),
    ).order_by().values("organization", "product", "location").annotate(
        total=Sum(F("quantity_reserved") - F("quantity_fulfilled") - F("quantity_released"))
    ).values("total")[:1]
    approved_inbound = PurchaseOrderLine.objects.filter(
        order__organization=OuterRef("organization"),
        order__location=OuterRef("location"),
        order__status=PurchaseOrder.Status.APPROVED,
        product=OuterRef("product"),
    ).order_by().values("product", "order__location").annotate(
        total=Sum(F("quantity") - F("quantity_received"))
    ).values("total")[:1]

    rules = ReorderRule.objects.filter(
        organization=organization,
        is_enabled=True,
        product__organization=organization,
        product__is_archived=False,
        location__organization=organization,
        location__is_active=True,
    ).select_related("product", "location").annotate(
        current_on_hand=Coalesce(Subquery(balance_value, output_field=decimal_field), zero, output_field=decimal_field),
        reserved_quantity=Coalesce(Subquery(open_reservations, output_field=decimal_field), zero, output_field=decimal_field),
        approved_inbound=Coalesce(Subquery(approved_inbound, output_field=decimal_field), zero, output_field=decimal_field),
    )
    results = []
    for rule in rules:
        position = rule.current_on_hand - rule.reserved_quantity + rule.approved_inbound
        if position <= rule.reorder_point:
            results.append({
                "rule": rule,
                "on_hand": rule.current_on_hand,
                "reserved": rule.reserved_quantity,
                "approved_inbound": rule.approved_inbound,
                "inventory_position": position,
                "suggested_quantity": max(Decimal("0.000"), rule.target_level - position),
            })
    return results
