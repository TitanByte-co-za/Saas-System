"""Review and import unfulfilled sales orders as non-reserving drafts."""
import csv
import hashlib
import io
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import Membership, Organization
from catalog.models import Product, ProductCode, StockLocation
from commerce.models import Party, SalesOrder, SalesOrderLine
from commerce.reporting import COMMERCIAL_EXPORT_COLUMNS

from .models import ImportedSalesOrderSource, SalesOrderImportBatch

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
MAX_SOURCE_ID = 128
MAX_QUANTITY = Decimal("999999999999999.999")
MAX_PRICE = Decimal("9999999999999999.99")
SOURCE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}$")


class SalesOrderImportError(ValueError):
    pass


def _authorize(organization, actor):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise SalesOrderImportError("An active manager membership is required.")


def _source_key(value):
    key = str(value or "").strip()
    if not SOURCE_KEY_RE.fullmatch(key):
        raise SalesOrderImportError("Enter a stable source workspace key (2–128 letters, numbers, periods, underscores, colons, or hyphens).")
    return key.casefold()


def _read_rows(upload):
    if getattr(upload, "size", 0) > MAX_BYTES:
        raise SalesOrderImportError("File exceeds the 5 MB limit.")
    try:
        raw = upload.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise SalesOrderImportError("File exceeds the 5 MB limit.")
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        if tuple(reader.fieldnames or ()) != COMMERCIAL_EXPORT_COLUMNS:
            raise SalesOrderImportError("This file does not match the current commercial export. Export sales orders again.")
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as error:
        raise SalesOrderImportError("The file must be a valid UTF-8 CSV export.") from error
    if not rows or len(rows) > MAX_ROWS:
        raise SalesOrderImportError("The file must contain between 1 and 5,000 data rows.")
    if any(None in row for row in rows):
        raise SalesOrderImportError("A CSV row has more values than the export header.")
    return [{key: (value if value is not None else "") for key, value in row.items()} for row in rows], hashlib.sha256(raw).hexdigest()


def _unique(queryset):
    matches = list(queryset[:2])
    return matches[0] if len(matches) == 1 else None


def _parse_source_date(value):
    parsed = parse_datetime(str(value or "").strip())
    if parsed is None or timezone.is_naive(parsed) or parsed > timezone.now() + timedelta(minutes=5):
        return None
    return parsed


def _resolve_order(organization, source_id, rows):
    errors = []
    first = rows[0]
    if any(row.get("record_type") != "orders" for row in rows):
        errors.append("Only sales-order export rows are accepted.")
    if any((row.get("record_id") or "").strip() != source_id for row in rows):
        errors.append("Document rows are inconsistent.")
    source_status = str(first.get("status") or "").strip()
    if any(str(row.get("status") or "").strip() != source_status for row in rows):
        errors.append("Source order status differs between lines.")
    if source_status not in ("open", "draft"):
        errors.append("Only an open unfulfilled order or an existing non-reserving draft can be staged for review.")
    if any(any(row.get(key) != first.get(key) for key in ("party_name", "location_name", "created_at", "status", "related_record_id")) for row in rows[1:]):
        errors.append("Header details differ between rows for this sales order.")
    source_created_at = _parse_source_date(first.get("created_at"))
    if source_created_at is None:
        errors.append("The source order creation time is missing, invalid, or in the future.")
    customer_name = str(first.get("party_name") or "").strip()
    customer = _unique(Party.objects.filter(
        organization=organization, kind=Party.Kind.CUSTOMER, is_archived=False, name__iexact=customer_name,
    ).order_by("pk")) if customer_name else None
    if customer is None:
        errors.append("Customer name is missing, inactive, unavailable, or ambiguous in this workspace.")
    location_name = str(first.get("location_name") or "").strip()
    location = _unique(StockLocation.objects.filter(
        organization=organization, is_active=True, name__iexact=location_name,
    ).order_by("pk")) if location_name else None
    if location is None:
        errors.append("Location name is missing, inactive, unavailable, or ambiguous in this workspace.")

    lines, seen_line_ids, seen_products = [], set(), set()
    for row in rows:
        line_id = str(row.get("line_id") or "").strip()
        code = str(row.get("product_code") or "").strip().upper()
        if not line_id or len(line_id) > MAX_SOURCE_ID or not code:
            errors.append("Every order line must include a valid source line ID and product code.")
            continue
        if line_id in seen_line_ids:
            errors.append("Duplicate source line identifiers were found within a sales order.")
        seen_line_ids.add(line_id)
        product_code = _unique(ProductCode.objects.filter(
            organization=organization, code=code, product__organization=organization,
            product__is_archived=False,
        ).select_related("product").order_by("pk"))
        product = product_code.product if product_code else None
        if product is None:
            errors.append(f"Product code {code} is missing, inactive, unavailable, or ambiguous in this workspace.")
            continue
        if product.pk in seen_products:
            errors.append(f"Product {code} occurs more than once in the sales order.")
        seen_products.add(product.pk)
        unit = str(row.get("product_unit") or "").strip()
        if not str(row.get("product_unit_verified") or "").strip().casefold() == "true":
            errors.append(f"Product {code} unit history is unverifiable for this order.")
        if unit != product.unit:
            errors.append(f"Product {code} unit does not exactly match the destination catalog.")
        if str(row.get("fulfillment_history_complete") or "").strip().casefold() != "true":
            errors.append(f"Product {code} may have incomplete historical dispatch details; this order cannot be verified as unfulfilled.")
        try:
            quantity = Decimal(str(row.get("quantity") or "").strip())
            if not quantity.is_finite() or quantity <= 0 or quantity.as_tuple().exponent < -3 or quantity > MAX_QUANTITY:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"Product {code} has an invalid order quantity.")
            continue
        try:
            dispatched = Decimal(str(row.get("quantity_dispatched") or "").strip())
            if not dispatched.is_finite() or dispatched != 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"Product {code} has dispatched or unverifiable source fulfillment; only lines with explicit zero dispatched quantity can be migrated.")
            continue
        try:
            price = Decimal(str(row.get("unit_price_amount_no_currency_or_tax") or "").strip())
            if not price.is_finite() or price < 0 or price.as_tuple().exponent < -2 or price > MAX_PRICE:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"Product {code} has an invalid saved price amount.")
            continue
        description = str(row.get("product_description") or "").strip()
        if not description or len(description) > 240:
            errors.append(f"Product {code} has a missing or overlong saved description.")
            continue
        lines.append({
            "source_line_id": line_id, "product_id": product.pk, "product_code": code,
            "product_unit": unit, "description": description,
            "quantity": format(quantity, "f"), "unit_price": format(price, "f"),
        })
    if not lines:
        errors.append("A sales order must contain at least one valid line.")
    return ({
        "source_record_id": source_id,
        "source_created_at": source_created_at.isoformat() if source_created_at else "",
        "source_status": source_status,
        "customer_id": customer.pk if customer else None,
        "location_id": location.pk if location else None,
        "customer_name_snapshot": customer_name,
        "location_name_snapshot": location_name,
        "lines": lines,
    }, errors)


def _known_exclusion_reason(rows):
    """Identify known safe-to-skip source documents before validating eligible rows."""
    if not rows or any(row.get("record_type") != "orders" for row in rows):
        return ""
    statuses = {str(row.get("status") or "").strip() for row in rows}
    if len(statuses) != 1:
        return ""
    status = next(iter(statuses))
    if status in {"complete", "cancelled"}:
        return f"Source status is {status}; fulfilled or cancelled orders are not imported."
    if status not in {"open", "draft"}:
        return ""
    for row in rows:
        try:
            dispatched = Decimal(str(row.get("quantity_dispatched") or "").strip())
        except (InvalidOperation, ValueError):
            return "Dispatch history is missing or unverifiable; the order is excluded."
        if not dispatched.is_finite() or dispatched != 0:
            return "The order has dispatched or invalid fulfillment quantities; it is excluded."
        if str(row.get("fulfillment_history_complete") or "").strip().casefold() != "true":
            return "Dispatch history is incomplete or ambiguous; the order is excluded."
    return ""


def stage_sales_order_import(*, organization, actor, uploaded_file, source_workspace_key):
    _authorize(organization, actor)
    key = _source_key(source_workspace_key)
    rows, digest = _read_rows(uploaded_file)
    grouped = {}
    errors = []
    for number, row in enumerate(rows, start=2):
        source_id = str(row.get("record_id") or "").strip()
        if not source_id or len(source_id) > MAX_SOURCE_ID or any(ord(char) < 32 for char in source_id):
            errors.append(f"Row {number}: source sales order ID must contain 1–128 printable characters.")
            continue
        grouped.setdefault(source_id, []).append(row)
    documents = []
    excluded_reasons = []
    for source_id, order_rows in grouped.items():
        exclusion = _known_exclusion_reason(order_rows)
        if exclusion:
            excluded_reasons.append({"source_record_id": source_id, "reason": exclusion})
            continue
        document, order_errors = _resolve_order(organization, source_id, order_rows)
        if order_errors:
            errors.extend(f"Order {source_id}: {message}" for message in order_errors)
        else:
            documents.append(document)
    return SalesOrderImportBatch.objects.create(
        organization=organization, created_by=actor, source_workspace_key=key,
        original_filename=str(getattr(uploaded_file, "name", "orders.csv"))[:255],
        file_sha256=digest, documents=documents, errors=errors,
        excluded_documents=len(excluded_reasons), excluded_reasons=excluded_reasons,
    )


@transaction.atomic
def commit_sales_order_import(*, organization, actor, batch_id, source_confirmed=False):
    _authorize(organization, actor)
    if source_confirmed is not True:
        raise SalesOrderImportError("Confirm that this file is an authorized export from the named source workspace.")
    batch = SalesOrderImportBatch.objects.select_for_update().filter(pk=batch_id, organization=organization).first()
    if batch is None:
        raise SalesOrderImportError("This sales order import batch is unavailable in the active workspace.")
    if batch.status == SalesOrderImportBatch.Status.COMPLETED:
        return batch, False
    if batch.errors or not batch.documents:
        raise SalesOrderImportError("Correct all preview errors before committing this batch.")
    Organization.objects.select_for_update().get(pk=organization.pk)
    if SalesOrderImportBatch.objects.filter(
        organization=organization, source_workspace_key=batch.source_workspace_key,
        status=SalesOrderImportBatch.Status.COMPLETED, file_sha256=batch.file_sha256,
    ).exists():
        raise SalesOrderImportError("This exact order export was already imported from this source workspace.")
    source_ids = [doc["source_record_id"] for doc in batch.documents]
    duplicate = ImportedSalesOrderSource.objects.filter(
        organization=organization, source_workspace_key=batch.source_workspace_key,
        source_record_id__in=source_ids,
    ).order_by("source_record_id").first()
    if duplicate:
        raise SalesOrderImportError(
            f"Source sales order {duplicate.source_record_id} from {batch.source_workspace_key} was already imported. "
            "Remove imported source orders from the export before importing the remaining orders."
        )

    from catalog.services import lock_products_for_quantity_history
    created_ids = []
    for document in batch.documents:
        customer = _unique(Party.objects.filter(
            organization=organization, kind=Party.Kind.CUSTOMER, is_archived=False,
            pk=document["customer_id"],
        ).order_by("pk"))
        location = _unique(StockLocation.objects.filter(
            organization=organization, is_active=True, pk=document["location_id"],
        ).order_by("pk"))
        if customer is None or location is None:
            raise SalesOrderImportError("A customer or location changed after preview. Upload a fresh order export.")
        product_ids = [line["product_id"] for line in document["lines"]]
        try:
            products = lock_products_for_quantity_history(organization=organization, product_ids=product_ids)
        except ValueError as error:
            raise SalesOrderImportError("A product changed after preview. Upload a fresh order export.") from error
        for line in document["lines"]:
            product = products.get(line["product_id"])
            mapped = _unique(ProductCode.objects.filter(
                organization=organization, product_id=line["product_id"], code=line["product_code"],
            ).order_by("pk"))
            if product is None or mapped is None or product.unit != line["product_unit"]:
                raise SalesOrderImportError("A product code or unit changed after preview. Upload a fresh order export.")
        source_date = _parse_source_date(document["source_created_at"])
        if source_date is None:
            raise SalesOrderImportError("The source creation time changed or became invalid after preview.")
        order = SalesOrder.objects.create(
            organization=organization, customer=customer, location=location,
            status=SalesOrder.Status.DRAFT, created_by=actor,
        )
        # The importer has already locked all mapped products in deterministic
        # order. These create no reservations and do not mutate stock.
        for line in document["lines"]:
            SalesOrderLine.objects.create(
                order=order, product=products[line["product_id"]],
                description=line["description"], quantity=Decimal(line["quantity"]),
                unit_price=Decimal(line["unit_price"]),
            )
        SalesOrder.objects.filter(pk=order.pk, organization=organization).update(created_at=source_date)
        ImportedSalesOrderSource.objects.create(
            organization=organization, source_workspace_key=batch.source_workspace_key,
            source_record_id=document["source_record_id"], source_created_at=source_date,
            batch=batch, sales_order=order,
        )
        created_ids.append(order.pk)
    batch.status = SalesOrderImportBatch.Status.COMPLETED
    batch.completed_at = timezone.now()
    batch.documents = [{**doc, "created_sales_order_id": str(order_id)} for doc, order_id in zip(batch.documents, created_ids)]
    batch.save(update_fields=("status", "completed_at", "documents"))
    return batch, True
