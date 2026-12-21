"""Preview/commit import of saved quotations exported by StockSystem."""
import csv
import hashlib
import io
import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import Membership, Organization
from catalog.models import Product, ProductCode
from commerce.models import Party, Quote
from commerce.reporting import COMMERCIAL_EXPORT_COLUMNS

from .models import ImportedQuoteSource, QuoteHistoryImportBatch

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
MAX_SOURCE_KEY = 128
MAX_SOURCE_ID = 128
MAX_QUANTITY = Decimal("999999999999999.999")
MAX_PRICE = Decimal("9999999999999999.99")
SOURCE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}$")


class QuoteHistoryImportError(ValueError):
    pass


def _authorize(organization, actor):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise QuoteHistoryImportError("An active manager membership is required.")


def normalize_source_workspace_key(value):
    key = str(value or "").strip()
    if not SOURCE_KEY_RE.fullmatch(key):
        raise QuoteHistoryImportError(
            "Enter a stable source workspace key (2–128 letters, numbers, periods, underscores, colons, or hyphens)."
        )
    return key.casefold()


def _read_rows(upload):
    if getattr(upload, "size", 0) > MAX_BYTES:
        raise QuoteHistoryImportError("File exceeds the 5 MB limit.")
    try:
        raw = upload.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise QuoteHistoryImportError("File exceeds the 5 MB limit.")
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if tuple(reader.fieldnames or ()) != COMMERCIAL_EXPORT_COLUMNS:
            raise QuoteHistoryImportError("This file does not match the current commercial export. Export quotations again.")
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as error:
        raise QuoteHistoryImportError("The file must be a valid UTF-8 CSV export.") from error
    if not rows or len(rows) > MAX_ROWS:
        raise QuoteHistoryImportError("The file must contain between 1 and 5,000 data rows.")
    if any(None in row for row in rows):
        raise QuoteHistoryImportError("A CSV row has more values than the export header.")
    return [{key: (value if value is not None else "") for key, value in row.items()} for row in rows], hashlib.sha256(raw).hexdigest()


def _unique(queryset):
    matches = list(queryset[:2])
    return matches[0] if len(matches) == 1 else None


def _parse_source_date(value):
    text = str(value or "").strip()
    parsed = parse_datetime(text)
    if parsed is None or timezone.is_naive(parsed):
        return None
    return parsed


def _safe_source_id(value):
    value = str(value or "").strip()
    if not value or len(value) > MAX_SOURCE_ID or any(ord(char) < 32 for char in value):
        return None
    return value


def _resolve_quote(organization, source_record_id, rows):
    errors = []
    first = rows[0]
    if any(row.get("record_type") != "quotes" for row in rows):
        errors.append("Only quotation export rows are accepted.")
    if any((row.get("record_id") or "").strip() != source_record_id for row in rows):
        errors.append("Document rows are inconsistent.")
    statuses = {str(row.get("status") or "").strip() for row in rows}
    if len(statuses) != 1 or next(iter(statuses), "") not in Quote.Status.values:
        errors.append("Every quote must have one supported status: draft, sent, accepted, or declined.")
    metadata = ("party_name", "created_at", "related_record_id")
    if any(any(row.get(key) != first.get(key) for key in metadata) for row in rows[1:]):
        errors.append("Header details differ between rows for this quote.")
    source_created_at = _parse_source_date(first.get("created_at"))
    if source_created_at is None:
        errors.append("The source quote creation time is missing or is not a timezone-aware ISO date.")
    customer_name = str(first.get("party_name") or "").strip()
    customer = _unique(Party.objects.filter(
        organization=organization, kind=Party.Kind.CUSTOMER, is_archived=False, name__iexact=customer_name,
    ).order_by("pk")) if customer_name else None
    if customer is None:
        errors.append("Customer name is missing, inactive, unavailable, or ambiguous in this workspace.")

    lines, seen_source_line_ids, seen_products = [], set(), set()
    for row in rows:
        line_id = str(row.get("line_id") or "").strip()
        code = str(row.get("product_code") or "").strip().upper()
        quantity_text = str(row.get("quantity") or "").strip()
        price_text = str(row.get("unit_price_amount_no_currency_or_tax") or "").strip()
        # Empty quotes are valid snapshots. Their export contains one all-empty line row.
        if not line_id and not code and not quantity_text and not price_text and not str(row.get("product_description") or "").strip():
            if len(rows) > 1:
                errors.append("An empty line row cannot appear alongside quote items.")
            continue
        if not line_id or not code:
            errors.append("Every quote line must include its source line ID and product code.")
            continue
        if line_id in seen_source_line_ids:
            errors.append("Duplicate source line identifiers were found within a quote.")
        seen_source_line_ids.add(line_id)
        product_code = _unique(ProductCode.objects.filter(
            organization=organization, code=code, product__organization=organization,
            product__is_archived=False,
        ).select_related("product").order_by("pk"))
        product = product_code.product if product_code else None
        if product is None:
            errors.append(f"Product code {code} is missing, inactive, unavailable, or ambiguous in this workspace.")
            continue
        if product.pk in seen_products:
            errors.append(f"Product {code} occurs more than once in the quote; the current quote workflow supports one line per product.")
        seen_products.add(product.pk)
        source_unit = str(row.get("product_unit") or "").strip()
        unit_verified = str(row.get("product_unit_verified") or "").strip().casefold() == "true"
        if not unit_verified:
            errors.append(f"Product {code} unit history is unverifiable because the source product was edited after this quote.")
        if source_unit != product.unit:
            errors.append(f"Product {code} unit does not exactly match the destination catalog; quantity was not reinterpreted.")
        try:
            quantity = Decimal(quantity_text)
            if not quantity.is_finite() or quantity <= 0 or quantity.as_tuple().exponent < -3 or quantity > MAX_QUANTITY:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"Product {code} has an invalid quantity.")
            continue
        try:
            price = Decimal(price_text)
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
            "product_id": product.pk,
            "product_code": code,
            "product_unit": source_unit,
            "description": description,
            "quantity": format(quantity, "f"),
            "unit_price": format(price, "f"),
        })
    return ({
        "source_record_id": source_record_id,
        "source_created_at": source_created_at.isoformat() if source_created_at else "",
        "source_enquiry_id_snapshot": str(first.get("related_record_id") or "").strip()[:MAX_SOURCE_ID],
        "status": next(iter(statuses), ""),
        "customer_id": customer.pk if customer else None,
        "customer_name_snapshot": customer_name,
        "lines": lines,
    }, errors)


def stage_quote_history_import(*, organization, actor, uploaded_file, source_workspace_key):
    _authorize(organization, actor)
    source_key = normalize_source_workspace_key(source_workspace_key)
    rows, digest = _read_rows(uploaded_file)
    grouped = {}
    errors = []
    for number, row in enumerate(rows, start=2):
        record_id = _safe_source_id(row.get("record_id"))
        if record_id is None:
            errors.append(f"Row {number}: source quote ID must contain 1–128 printable characters.")
            continue
        grouped.setdefault(record_id, []).append(row)
    documents = []
    for record_id, quote_rows in grouped.items():
        document, quote_errors = _resolve_quote(organization, record_id, quote_rows)
        if quote_errors:
            errors.extend(f"Quote {record_id}: {message}" for message in quote_errors)
        else:
            documents.append(document)
    return QuoteHistoryImportBatch.objects.create(
        organization=organization, created_by=actor, source_workspace_key=source_key,
        original_filename=str(getattr(uploaded_file, "name", "quotes.csv"))[:255],
        file_sha256=digest, documents=documents, errors=errors,
    )


@transaction.atomic
def commit_quote_history_import(*, organization, actor, batch_id, source_confirmed=False):
    _authorize(organization, actor)
    if source_confirmed is not True:
        raise QuoteHistoryImportError("Confirm that this file is an authorized export from the named source workspace.")
    batch = QuoteHistoryImportBatch.objects.select_for_update().filter(pk=batch_id, organization=organization).first()
    if batch is None:
        raise QuoteHistoryImportError("This quote import batch is unavailable in the active workspace.")
    if batch.status == QuoteHistoryImportBatch.Status.COMPLETED:
        return batch, False
    if batch.errors or not batch.documents:
        raise QuoteHistoryImportError("Correct all preview errors before committing this batch.")
    Organization.objects.select_for_update().get(pk=organization.pk)
    if QuoteHistoryImportBatch.objects.filter(
        organization=organization, source_workspace_key=batch.source_workspace_key,
        status=QuoteHistoryImportBatch.Status.COMPLETED, file_sha256=batch.file_sha256,
    ).exists():
        raise QuoteHistoryImportError("This exact quote export was already imported from this source workspace.")
    source_ids = [doc["source_record_id"] for doc in batch.documents]
    duplicate = ImportedQuoteSource.objects.filter(
        organization=organization, source_workspace_key=batch.source_workspace_key,
        source_record_id__in=source_ids,
    ).order_by("source_record_id").first()
    if duplicate:
        raise QuoteHistoryImportError(
            f"Source quote {duplicate.source_record_id} from {batch.source_workspace_key} was already imported. "
            "Remove imported source records from the export before importing the remaining quotes."
        )
    from commerce.services import CommerceError, create_quote

    created_ids = []
    for document in batch.documents:
        customer = _unique(Party.objects.filter(
            organization=organization, kind=Party.Kind.CUSTOMER, is_archived=False,
            pk=document["customer_id"],
        ).order_by("pk"))
        if customer is None:
            raise QuoteHistoryImportError("A customer changed after preview. Upload a fresh quote export.")
        source_date = _parse_source_date(document["source_created_at"])
        if source_date is None:
            raise QuoteHistoryImportError("A source quote timestamp changed or became invalid after preview.")
        expected_units = {}
        resolved_lines = []
        for line in document["lines"]:
            product = Product.objects.filter(
                organization=organization, pk=line["product_id"], is_archived=False,
            ).first()
            code = _unique(ProductCode.objects.filter(
                organization=organization, product_id=line["product_id"], code=line["product_code"],
            ).order_by("pk"))
            if product is None or code is None or product.unit != line["product_unit"]:
                raise QuoteHistoryImportError("A product code or unit changed after preview. Upload a fresh export.")
            expected_units[product.pk] = line["product_unit"]
            resolved_lines.append((product.pk, line["quantity"], line["unit_price"]))
        if resolved_lines:
            try:
                quote = create_quote(
                    organization=organization, actor=actor, customer=customer,
                    lines=resolved_lines, expected_units=expected_units,
                )
            except CommerceError as error:
                raise QuoteHistoryImportError(str(error)) from error
        else:
            quote = Quote.objects.create(
                organization=organization, customer=customer, created_by=actor,
                customer_name_snapshot=document["customer_name_snapshot"],
                contact_name_snapshot="", contact_email_snapshot="", contact_phone_snapshot="",
            )
        # The quote creation service locks mapped product rows. Recheck source
        # code references while those locks are held so a concurrent code edit
        # cannot invalidate preview mappings between resolution and insert.
        for line in document["lines"]:
            if not ProductCode.objects.filter(
                organization=organization, product_id=line["product_id"], code=line["product_code"],
            ).exists():
                raise QuoteHistoryImportError("A product code changed after preview. Upload a fresh quote export.")
        # QuoteLine has no description snapshot from source and Quote.created_at is
        # auto_now_add. These import-only updates preserve the exported description,
        # customer label and source date within the same atomic transaction.
        Quote.objects.filter(pk=quote.pk, organization=organization).update(
            status=document["status"], customer_name_snapshot=document["customer_name_snapshot"],
            contact_name_snapshot="", contact_email_snapshot="", contact_phone_snapshot="",
            created_at=source_date,
        )
        for line in document["lines"]:
            quote.lines.filter(product_id=line["product_id"]).update(description=line["description"])
        ImportedQuoteSource.objects.create(
            organization=organization,
            source_workspace_key=batch.source_workspace_key,
            source_record_id=document["source_record_id"],
            source_created_at=source_date,
            source_enquiry_id_snapshot=document["source_enquiry_id_snapshot"],
            batch=batch,
            quote=quote,
        )
        created_ids.append(quote.pk)
    batch.status = QuoteHistoryImportBatch.Status.COMPLETED
    batch.completed_at = timezone.now()
    batch.documents = [{**doc, "created_quote_id": str(quote_id)} for doc, quote_id in zip(batch.documents, created_ids)]
    batch.save(update_fields=("status", "completed_at", "documents"))
    return batch, True
