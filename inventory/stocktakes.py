import uuid
from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from accounts.models import Membership
from catalog.models import Product, StockLocation
from .models import StockBalance, StockMovement, Stocktake, StocktakeLine, StockTransaction
from .services import StockError, apply_stock_transaction

_STOCKTAKE_NAMESPACE = uuid.UUID("dd8f1e20-c492-4cad-a186-2ddc3f448f93")


def _snapshot_lines(*, stocktake, organization, location):
    products = list(Product.objects.filter(organization=organization, is_archived=False).order_by("pk"))
    # Lock a row for every active product, including zero-stock products, so the
    # balance snapshot and movement watermark cannot straddle an in-flight write.
    for product in products:
        StockBalance.objects.get_or_create(organization=organization, product=product, location=location)
    balances = {
        balance.product_id: balance.on_hand
        for balance in StockBalance.objects.select_for_update().filter(
            organization=organization, location=location, product__in=products,
        ).order_by("product_id")
    }
    watermarks = dict(StockMovement.objects.filter(organization=organization, location=location)
        .values("product_id").annotate(watermark=Max("pk")).values_list("product_id", "watermark"))
    StocktakeLine.objects.bulk_create([
        StocktakeLine(stocktake=stocktake, product=product, expected_quantity=balances[product.pk], movement_watermark=watermarks.get(product.pk) or 0)
        for product in products
    ])


def create_stocktake(*, organization, actor, location_id):
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER, Membership.Role.STAFF)).exists():
        raise StockError("An active stock operator membership is required.")
    location = StockLocation.objects.filter(organization=organization, pk=location_id, is_active=True).first()
    if location is None:
        raise StockError("Location is unavailable in this organization.")
    with transaction.atomic():
        stocktake = Stocktake.objects.create(organization=organization, location=location, created_by=actor)
        _snapshot_lines(stocktake=stocktake, organization=organization, location=location)
    return stocktake


@transaction.atomic
def restart_stocktake(*, organization, actor, stocktake_id):
    """Close a stale attempt and start a fresh snapshot at the same location."""
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER, Membership.Role.STAFF)).exists():
        raise StockError("An active stock operator membership is required.")
    previous = Stocktake.objects.select_for_update().filter(organization=organization, pk=stocktake_id).first()
    if previous is None or previous.status != Stocktake.Status.OPEN:
        raise StockError("Only an open stocktake can be restarted.")
    location = StockLocation.objects.filter(organization=organization, pk=previous.location_id, is_active=True).first()
    if location is None:
        raise StockError("The stocktake location is no longer active.")
    previous.status = Stocktake.Status.CANCELLED
    previous.save(update_fields=("status",))
    current = Stocktake.objects.create(organization=organization, location=location, created_by=actor)
    _snapshot_lines(stocktake=current, organization=organization, location=location)
    return current


def record_stocktake_count(*, organization, actor, line_id, raw_quantity):
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER, Membership.Role.STAFF)).exists():
        raise StockError("An active stock operator membership is required.")
    try:
        quantity = Decimal(raw_quantity)
    except Exception as error:
        raise StockError("Enter a valid counted quantity.") from error
    if not quantity.is_finite() or quantity < 0 or quantity.as_tuple().exponent < -3 or quantity > Decimal("999999999999999.999"):
        raise StockError("Count must be non-negative, at most three decimal places, and within the supported range.")
    with transaction.atomic():
        reference = StocktakeLine.objects.filter(pk=line_id, stocktake__organization=organization).values("stocktake_id").first()
        if reference is None:
            raise StockError("Stocktake line is unavailable in this organization.")
        stocktake = Stocktake.objects.select_for_update().filter(pk=reference["stocktake_id"], organization=organization).first()
        if stocktake is None or stocktake.status != Stocktake.Status.OPEN:
            raise StockError("Only open stocktakes can be changed.")
        line = StocktakeLine.objects.select_for_update().get(pk=line_id, stocktake=stocktake)
        line.counted_quantity = quantity
        line.save(update_fields=("counted_quantity",))
    return line


def record_stocktake_counts(*, organization, actor, stocktake_id, raw_counts):
    """Save any submitted subset of one stocktake's product counts atomically."""
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER, Membership.Role.STAFF)).exists():
        raise StockError("An active stock operator membership is required.")
    normalized = {}
    for raw_line_id, raw_quantity in raw_counts.items():
        try:
            line_id = int(raw_line_id)
            quantity = Decimal(raw_quantity)
        except Exception as error:
            raise StockError("One or more counts are invalid.") from error
        if line_id <= 0 or not quantity.is_finite() or quantity < 0 or quantity.as_tuple().exponent < -3 or quantity > Decimal("999999999999999.999"):
            raise StockError("Counts must be non-negative, at most three decimal places, and within the supported range.")
        normalized[line_id] = quantity
    if not normalized:
        raise StockError("Enter at least one count before saving.")
    with transaction.atomic():
        stocktake = Stocktake.objects.select_for_update().filter(organization=organization, pk=stocktake_id).first()
        if stocktake is None or stocktake.status != Stocktake.Status.OPEN:
            raise StockError("Only open stocktakes can be changed.")
        lines = list(StocktakeLine.objects.select_for_update().filter(stocktake=stocktake, pk__in=normalized).order_by("pk"))
        if len(lines) != len(normalized):
            raise StockError("One or more product lines do not belong to this stocktake.")
        for line in lines:
            line.counted_quantity = normalized[line.pk]
        StocktakeLine.objects.bulk_update(lines, ("counted_quantity",))
    return len(lines)


def post_stocktake(*, organization, actor, stocktake_id):
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)).exists():
        raise StockError("A manager or administrator must post a stocktake.")
    with transaction.atomic():
        stocktake = Stocktake.objects.select_for_update().filter(organization=organization, pk=stocktake_id).first()
        if stocktake is None:
            raise StockError("Stocktake is unavailable in this organization.")
        if stocktake.status != Stocktake.Status.OPEN:
            raise StockError("Only open stocktakes can be posted.")
        # Lock only count-line rows. Locking the joined Product rows before
        # balances inverts the normal ledger order (balance, then movement FK
        # checks on Product) and can deadlock a simultaneous stock write.
        lines = list(stocktake.lines.select_for_update(of=("self",)).select_related("product").order_by("product_id"))
        if not lines or any(line.counted_quantity is None for line in lines):
            raise StockError("Count every listed product before posting this stocktake.")
        if any(line.product.organization_id != organization.id or line.product.is_archived for line in lines) or stocktake.location.organization_id != organization.id:
            raise StockError("Stocktake contains an unavailable product or location.")
        # Lock every affected balance in product order before inspecting the ledger.
        # Normal stock writes take these same locks, so a write cannot slip between
        # stale-count verification and variance posting.
        balances = {}
        for line in lines:
            balance, _ = StockBalance.objects.get_or_create(
                organization=organization, product=line.product, location=stocktake.location,
            )
            balances[line.product_id] = StockBalance.objects.select_for_update().get(pk=balance.pk)
        for line in lines:
            if StockMovement.objects.filter(
                organization=organization, product=line.product, location=stocktake.location,
                pk__gt=line.movement_watermark,
            ).exists():
                raise StockError("Stock moved after the count began. Restart this stocktake before posting.")
            if balances[line.product_id].on_hand != line.expected_quantity:
                raise StockError("Stock changed after the count began. Restart this stocktake before posting.")
            delta = line.counted_quantity - line.expected_quantity
            if delta:
                key = uuid.uuid5(_STOCKTAKE_NAMESPACE, f"{stocktake.pk}:{line.pk}")
                apply_stock_transaction(
                    organization=organization, actor=actor, product_id=line.product_id,
                    kind=StockTransaction.Kind.ADJUST,
                    changes=[(stocktake.location, delta)], reason=f"Stocktake #{stocktake.pk} variance",
                    idempotency_key=key,
                    expected_balances={stocktake.location_id: line.expected_quantity},
                )
            # A zero variance must not create a zero movement (the ledger rejects those).
        stocktake.status = Stocktake.Status.POSTED
        stocktake.posted_at = timezone.now()
        stocktake.save(update_fields=("status", "posted_at"))
    return stocktake


def cancel_stocktake(*, organization, actor, stocktake_id):
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)).exists():
        raise StockError("A manager or administrator must cancel a stocktake.")
    with transaction.atomic():
        stocktake = Stocktake.objects.select_for_update().filter(organization=organization, pk=stocktake_id).first()
        if stocktake is None:
            raise StockError("Stocktake is unavailable in this organization.")
        if stocktake.status != Stocktake.Status.OPEN:
            raise StockError("Only open stocktakes can be cancelled.")
        stocktake.status = Stocktake.Status.CANCELLED
        stocktake.save(update_fields=("status",))
    return stocktake
