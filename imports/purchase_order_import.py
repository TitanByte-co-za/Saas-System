"""Staged, review-only migration of zero-receipt draft purchase orders."""
import csv
import hashlib
import io
from datetime import date
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from accounts.models import Membership, Organization
from catalog.models import Product, ProductCode, StockLocation
from commerce.models import Party
from commerce.reporting import COMMERCIAL_EXPORT_COLUMNS
from .models import ImportedPurchaseOrderSource, PurchaseOrderImportBatch

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000

class PurchaseOrderImportError(ValueError):
    pass

def _authorize(organization, actor):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise PurchaseOrderImportError("An active catalog manager membership is required.")

def _read_rows(upload):
    if getattr(upload, "size", 0) > MAX_BYTES:
        raise PurchaseOrderImportError("File exceeds the 5 MB limit.")
    try:
        raw = upload.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise PurchaseOrderImportError("File exceeds the 5 MB limit.")
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if tuple(reader.fieldnames or ()) != COMMERCIAL_EXPORT_COLUMNS:
            raise PurchaseOrderImportError("This file does not match the current commercial export. Export purchase orders again; older exports without product_unit and product_unit_verified columns cannot be imported safely.")
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as error:
        raise PurchaseOrderImportError("The file must be a valid UTF-8 CSV export.") from error
    if not rows or len(rows) > MAX_ROWS:
        raise PurchaseOrderImportError("The file must contain between 1 and 5,000 data rows.")
    if any(None in row for row in rows):
        raise PurchaseOrderImportError("A CSV row has more values than the export header.")
    # DictReader yields None for a blank cell (and when a short row omits
    # trailing cells). Treat blanks uniformly before field-level validation.
    rows = [{key: (value if value is not None else "") for key, value in row.items()} for row in rows]
    return rows, hashlib.sha256(raw).hexdigest()

def _unique(queryset, **filters):
    matches = list(queryset.filter(**filters)[:2])
    return matches[0] if len(matches) == 1 else None

def _resolve_document(org, rows):
    errors = []
    first = rows[0]
    source_record_id = (first.get("record_id") or "").strip()
    if not source_record_id or len(source_record_id) > 128:
        errors.append("Source purchase order ID must contain between 1 and 128 characters.")
    if any(row.get("record_type") != "purchase-orders" for row in rows):
        errors.append("Only purchase-orders export rows are accepted.")
    if any(row.get("record_id") != first.get("record_id") for row in rows):
        errors.append("Document rows are inconsistent.")
    if any(row.get("status") != "draft" for row in rows):
        errors.append("Only draft purchase orders can be migrated.")
    try:
        received_nonzero = any(Decimal(row.get("quantity_received") or "0") != 0 for row in rows)
    except (InvalidOperation, ValueError):
        received_nonzero = True
    if received_nonzero:
        errors.append("Only purchase orders with valid zero received quantity can be migrated.")
    if any((row.get("restock_quantity") or "").strip() for row in rows):
        errors.append("Unexpected return quantity was found in purchase order data.")
    if any((row.get("unit_price_amount_no_currency_or_tax") or "").strip() for row in rows):
        errors.append("Unexpected unit-price data was found in purchase order rows; current PO exports do not store item prices.")
    metadata = ("party_name", "location_name", "status", "created_at", "expected_delivery_date")
    if any(any(row.get(key) != first.get(key) for key in metadata) for row in rows[1:]):
        errors.append("Header details differ between rows for this purchase order.")
    expected_delivery_date = None
    raw_expected_delivery_date = (first.get("expected_delivery_date") or "").strip()
    if raw_expected_delivery_date:
        try:
            expected_delivery_date = date.fromisoformat(raw_expected_delivery_date)
            if expected_delivery_date.isoformat() != raw_expected_delivery_date:
                raise ValueError
        except ValueError:
            errors.append("Expected delivery date must use YYYY-MM-DD format.")
    if len(rows) == 1 and not first.get("line_id"):
        errors.append("Purchase order has no line items.")
    supplier = _unique(Party.objects.filter(organization=org, kind=Party.Kind.SUPPLIER, is_archived=False), name__iexact=first.get("party_name", ""))
    if supplier is None: errors.append("Supplier name is missing, inactive, unavailable, or ambiguous in this workspace.")
    location = _unique(StockLocation.objects.filter(organization=org, is_active=True), name__iexact=first.get("location_name", ""))
    if location is None: errors.append("Location name is missing, inactive, unavailable, or ambiguous in this workspace.")
    lines, seen = [], set()
    for row in rows:
        if not row.get("line_id") or not row.get("product_code"):
            errors.append("Every purchase order row must identify a line and product code.")
            continue
        if row["line_id"] in seen:
            errors.append("Duplicate source line identifiers were found.")
        seen.add(row["line_id"])
        code = row.get("product_code", "").strip()
        product_code = _unique(ProductCode.objects.filter(
            organization=org, code=code, product__organization=org, product__is_archived=False,
        ), code=code)
        product = product_code.product if product_code else None
        if product is None:
            errors.append(f"Product code {code or '(blank)'} is missing, inactive, unavailable, or ambiguous in this workspace.")
            continue
        expected_unit = (row.get("product_unit") or "").strip()
        if expected_unit != product.unit:
            errors.append(f"Product {code} unit does not exactly match the destination catalog; quantities were not reinterpreted.")
        if (row.get("product_unit_verified") or "").strip().casefold() != "true":
            errors.append(f"Product {code} unit history is unverifiable for this purchase order; export and migrate only records whose product was not edited after the order was created.")
        try:
            quantity = Decimal(row.get("quantity", ""))
            if not quantity.is_finite() or quantity <= 0 or quantity.as_tuple().exponent < -3 or quantity > Decimal("999999999999999.999"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"Product {code} has an invalid quantity.")
            continue
        if product.pk in {entry["product_id"] for entry in lines}:
            errors.append(f"Product {code} occurs more than once in the same purchase order.")
        description = (row.get("product_description") or "").strip()
        lines.append({"product_id": product.pk, "product_code": code, "product_unit": expected_unit,
                      "quantity": format(quantity, "f"), "description": description[:240]})
    if errors:
        return None, errors
    return {"source_record_id": source_record_id, "supplier_id": supplier.pk, "location_id": location.pk,
            "lines": lines, "party_name": supplier.name, "location_name": location.name,
            "expected_delivery_date": expected_delivery_date.isoformat() if expected_delivery_date else ""}, []

def stage_purchase_order_import(*, organization, actor, uploaded_file):
    _authorize(organization, actor)
    rows, digest = _read_rows(uploaded_file)
    grouped = {}
    errors = []
    for number, row in enumerate(rows, start=2):
        record_id = row.get("record_id", "").strip()
        if not record_id:
            errors.append(f"Row {number}: record_id is required.")
            continue
        grouped.setdefault(record_id, []).append(row)
    documents = []
    excluded = 0
    for record_id, doc_rows in grouped.items():
        if (all(row.get("record_type") == "purchase-orders" for row in doc_rows)
                and len({row.get("status") for row in doc_rows}) == 1
                and doc_rows[0].get("status") != "draft"):
            excluded += 1
            continue
        document, doc_errors = _resolve_document(organization, doc_rows)
        if document: documents.append(document)
        errors.extend(f"Purchase order {record_id}: {message}" for message in doc_errors)
    return PurchaseOrderImportBatch.objects.create(organization=organization, created_by=actor,
        original_filename=uploaded_file.name[:255], file_sha256=digest,
        documents=documents, errors=errors, excluded_documents=excluded)

@transaction.atomic
def commit_purchase_order_import(*, organization, actor, batch_id):
    _authorize(organization, actor)
    batch = PurchaseOrderImportBatch.objects.select_for_update().filter(pk=batch_id, organization=organization).first()
    if batch is None:
        raise PurchaseOrderImportError("This purchase order import batch is unavailable in the active workspace.")
    if batch.status == PurchaseOrderImportBatch.Status.COMPLETED:
        return batch, False
    if batch.errors or not batch.documents:
        raise PurchaseOrderImportError("Correct all preview errors before committing this batch.")
    # Serialize commits per workspace before checking whether this exact export
    # has already produced drafts. Batch-level locking alone cannot prevent a
    # user from uploading the same source file into two different batches.
    Organization.objects.select_for_update().get(pk=organization.pk)
    source_ids = [document["source_record_id"] for document in batch.documents]
    previously_imported = set(ImportedPurchaseOrderSource.objects.filter(
        organization=organization, source_record_id__in=source_ids,
    ).values_list("source_record_id", flat=True))
    if previously_imported:
        duplicate = sorted(previously_imported)[0]
        raise PurchaseOrderImportError(f"Source purchase order {duplicate} was already imported. Remove existing documents from the export before importing the remaining orders.")
    if PurchaseOrderImportBatch.objects.filter(
        organization=organization,
        status=PurchaseOrderImportBatch.Status.COMPLETED,
        file_sha256=batch.file_sha256,
    ).exists():
        raise PurchaseOrderImportError("This exact export was already imported. Review the completed import batch instead of creating duplicate purchase orders.")
    from commerce.services import CommerceError, create_purchase_order
    # Re-resolve every exact mapping under the commit transaction; no staged ID
    # is trusted as authority after preview.
    created = []
    try:
        for document in batch.documents:
            supplier = _unique(Party.objects.filter(organization=organization, kind=Party.Kind.SUPPLIER, is_archived=False), pk=document["supplier_id"])
            location = _unique(StockLocation.objects.filter(organization=organization, is_active=True), pk=document["location_id"])
            if supplier is None or location is None:
                raise PurchaseOrderImportError("A supplier or location changed after preview. Upload a fresh export.")
            resolved_lines = [(line["product_id"], line["quantity"]) for line in document["lines"]]
            try:
                order = create_purchase_order(organization=organization, actor=actor, supplier=supplier, location=location, lines=resolved_lines)
            except CommerceError as error:
                raise PurchaseOrderImportError(str(error)) from error
            # The imported document stays a draft. Carry its expected supplier
            # date only as reference data; approval remains an explicit manager
            # action and this migration never contacts the supplier or changes stock.
            order.expected_delivery_date = document.get("expected_delivery_date") or None
            order.save(update_fields=("expected_delivery_date",))
            from commerce.models import PurchaseOrderLine
            # The established service has now acquired product locks in its
            # stable order. Check the migration's exact code/unit boundary while
            # those locks remain held; failure rolls this draft and batch back.
            for line in document["lines"]:
                product = Product.objects.filter(pk=line["product_id"], organization=organization, is_archived=False).first()
                mapped = _unique(ProductCode.objects.select_for_update().filter(organization=organization, product=product), code=line["product_code"]) if product else None
                if product is None or mapped is None or product.unit != line["product_unit"]:
                    raise PurchaseOrderImportError("A product code or unit changed after preview. Upload a fresh export.")
            for line in document["lines"]:
                PurchaseOrderLine.objects.filter(order=order, product_id=line["product_id"]).update(description=line["description"])
            ImportedPurchaseOrderSource.objects.create(
                organization=organization,
                source_record_id=document["source_record_id"],
                batch=batch,
                purchase_order=order,
            )
            created.append(order.pk)
    except Exception:
        raise
    batch.status = PurchaseOrderImportBatch.Status.COMPLETED
    batch.completed_at = timezone.now()
    batch.documents = [{**document, "created_purchase_order_id": str(order_id)} for document, order_id in zip(batch.documents, created)]
    batch.save(update_fields=("status", "completed_at", "documents"))
    return batch, True
