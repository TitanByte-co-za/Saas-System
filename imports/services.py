import csv
import hashlib
import io
import json
import re
import uuid
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import PurePath

from defusedxml.common import DefusedXmlException
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import Organization
from accounts.models import Membership
from catalog.codes import validate_code
from catalog.models import Category, ProductCode, StockLocation
from catalog.services import CodeConflict
from .models import ImportBatch, ImportRow

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 25 * 1024 * 1024
# A 5 MB file bound and bounded XLSX expansion keep this useful for ordinary
# catalogue migrations without accepting unbounded request or transaction work.
MAX_ROWS = 5000
MAX_COLUMNS = 40
MAX_INPUT_ROWS = MAX_ROWS + 1
REQUIRED_FIELDS = {"product_name", "category"}
HEADER_ALIASES = {
    "product": "product_name", "name": "product_name", "item_name": "product_name",
    "category_name": "category", "primary_code": "stock_code", "code": "stock_code",
    "aliases": "alternate_codes", "location": "location_code", "on_hand": "quantity", "stock_quantity": "quantity", "archived": "is_archived",
}

class ImportValidationError(Exception):
    pass

def _normalize_header(value):
    key = re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
    return HEADER_ALIASES.get(key, key)


def _has_cell_data(value):
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None

MAPPABLE_FIELDS = {
    "product_name", "category", "stock_code", "alternate_codes", "unit",
    "supplier_codes", "description", "is_archived", "location_code", "quantity",
}


def _read_records(content, filename, column_mapping=None):
    suffix = PurePath(filename).suffix.lower()
    if suffix == ".csv":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ImportValidationError("CSV files must use UTF-8 encoding.") from error
        if "\x00" in text:
            raise ImportValidationError("The file contains invalid characters.")
        try:
            reader = csv.reader(io.StringIO(text, newline=""))
            rows = []
            for row in reader:
                if len(rows) >= MAX_INPUT_ROWS:
                    raise ImportValidationError(f"A file may contain at most {MAX_ROWS} data rows.")
                if len(row) > MAX_COLUMNS:
                    raise ImportValidationError(f"A file may contain at most {MAX_COLUMNS} columns.")
                rows.append(row)
        except ImportValidationError:
            raise
        except csv.Error as error:
            raise ImportValidationError("The CSV structure is invalid.") from error
    elif suffix == ".xlsx":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                if len(archive.infolist()) > 1000 or sum(item.file_size for item in archive.infolist()) > MAX_XLSX_UNCOMPRESSED_BYTES:
                    raise ImportValidationError("The spreadsheet expands beyond the allowed size.")
                if any(item.file_size > MAX_XLSX_UNCOMPRESSED_BYTES for item in archive.infolist()):
                    raise ImportValidationError("The spreadsheet contains an oversized component.")
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            try:
                sheet = workbook.active
                if sheet.max_row > MAX_INPUT_ROWS or sheet.max_column > MAX_COLUMNS:
                    raise ImportValidationError(f"A file may contain at most {MAX_ROWS} data rows and {MAX_COLUMNS} columns.")
                rows = [list(row) for row in sheet.iter_rows(max_row=MAX_INPUT_ROWS, max_col=sheet.max_column, values_only=True)]
            finally:
                workbook.close()
        except ImportValidationError:
            raise
        except Exception as error:
            raise ImportValidationError("The spreadsheet could not be read. Upload a valid .xlsx workbook.") from error
    else:
        raise ImportValidationError("Upload a .csv or .xlsx file.")
    if not rows:
        raise ImportValidationError("The file is empty.")
    raw_headers = [str(value or "").strip() for value in rows[0]]
    normalized_headers = [_normalize_header(value) for value in raw_headers]
    if len(normalized_headers) != len(set(normalized_headers)):
        raise ImportValidationError("The file contains duplicate columns after header normalization.")
    # Ignore unfamiliar headers until the user explicitly maps them. Treating
    # every normalized label as a field makes a legitimate custom mapping look
    # like a duplicate assignment to an unknown pseudo-field.
    header_indices = {key: index for index, key in enumerate(normalized_headers) if key in MAPPABLE_FIELDS}
    mapped_indices = {}
    for target, source in (column_mapping or {}).items():
        if not source:
            continue
        if target not in MAPPABLE_FIELDS:
            raise ImportValidationError("A column mapping target is not supported.")
        matches = [index for index, header in enumerate(raw_headers) if header.casefold() == str(source).strip().casefold()]
        if len(matches) != 1:
            raise ImportValidationError(f"Column '{source}' was not found exactly once in the file header.")
        index = matches[0]
        if index in mapped_indices.values():
            raise ImportValidationError("Each source column can be mapped to only one product field.")
        # A column may already have been recognized through a standard alias
        # (for example, "Stock Code"). Do not let an explicit mapping silently
        # reuse that same data for a second field.
        if any(auto_index == index and auto_target != target for auto_target, auto_index in header_indices.items()):
            raise ImportValidationError("Each source column can be mapped to only one product field.")
        mapped_indices[target] = index
    for target, index in mapped_indices.items():
        existing_index = header_indices.get(target)
        if existing_index is not None and existing_index != index:
            raise ImportValidationError(f"More than one file column maps to {target}. Leave its mapping blank or remove the duplicate source column.")
        header_indices[target] = index
    headers = list(header_indices)
    if not REQUIRED_FIELDS.issubset(set(headers)):
        raise ImportValidationError("The header row must include product_name and category (common name variants are accepted).")
    if len(rows) - 1 > MAX_ROWS:
        raise ImportValidationError(f"A file may contain at most {MAX_ROWS} data rows.")
    records = []
    for row_number, values in enumerate(rows[1:], start=2):
        if any(
            _has_cell_data(value) and (index >= len(raw_headers) or not raw_headers[index])
            for index, value in enumerate(values)
        ):
            raise ImportValidationError(f"Row {row_number} contains data under a blank or missing column heading.")
        if not any(_has_cell_data(value) for value in values):
            continue
        record = {}
        for key, index in header_indices.items():
            value = values[index] if index < len(values) else ""
            record[key] = "" if value is None else str(value).strip()
        records.append(record)
    if not records:
        raise ImportValidationError("The file has a header but no product rows.")
    return records

def _validate_records(organization, records, row_numbers=None):
    categories = {item.name.casefold(): item for item in Category.objects.filter(organization=organization)}
    locations = {item.code.upper(): item for item in StockLocation.objects.filter(organization=organization, is_active=True)}
    from commerce.models import Party
    suppliers = {item.name.strip().casefold(): item for item in Party.objects.filter(
        organization=organization, kind=Party.Kind.SUPPLIER, is_archived=False)}
    from commerce.models import SupplierProductCode
    existing_supplier_codes = {(supplier_id, code): product_id for supplier_id, code, product_id in SupplierProductCode.objects.filter(
        organization=organization, supplier__organization=organization,
        supplier__kind=Party.Kind.SUPPLIER, product__organization=organization,
    ).values_list("supplier_id", "code", "product_id")}
    existing_code_rows = list(ProductCode.objects.filter(organization=organization).select_related("product", "product__category"))
    existing_codes = {item.code for item in existing_code_rows}
    existing_by_code = {item.code: item.product for item in existing_code_rows}
    seen_codes = {}
    seen_supplier_codes = {}
    product_groups = {}
    staged = []
    for index, data in enumerate(records):
        row_number = row_numbers[index] if row_numbers else index + 2
        errors = []
        raw_name = data.get("product_name", "").strip()
        name = raw_name[:200]
        category_name = data.get("category", "").strip()
        if len(category_name) > 100:
            errors.append("Category name must be 100 characters or fewer.")
            category_name = category_name[:100]
        if not name:
            errors.append("Product name is required and must be 200 characters or fewer.")
        if len(raw_name) > 200:
            errors.append("Product name is required and must be 200 characters or fewer.")
        category = categories.get(category_name.casefold()) if category_name else None
        if category is None:
            errors.append("Category was not found in this organization.")
        code = data.get("stock_code", "").strip()
        if len(code) > 64:
            errors.append("Codes must be 64 characters or fewer.")
            code = code[:64]
        if code:
            try:
                code = validate_code(code)
            except ValueError as error:
                errors.append(str(error))
        group_key = f"code:{code}" if code and re.fullmatch(r"[A-Z0-9][A-Z0-9._/-]*", code) else f"row:{row_number}"
        raw_aliases = data.get("alternate_codes", "")
        if len(raw_aliases) > 4000 or len(re.split(r"[|;\n]", raw_aliases)) > 50:
            errors.append("Use at most 50 alternate codes per product.")
            raw_aliases = ""
        aliases = []
        row_aliases = set()
        for raw_alias in re.split(r"[|;\n]", raw_aliases):
            if not raw_alias.strip():
                continue
            try:
                alias = validate_code(raw_alias)
            except ValueError as error:
                errors.append(str(error))
                continue
            if alias in row_aliases or alias == code:
                errors.append(f"Code {alias} appears more than once in this product row.")
            else:
                aliases.append(alias)
            row_aliases.add(alias)
        raw_supplier_codes = data.get("supplier_codes", "")
        supplier_codes = []
        if len(raw_supplier_codes) > 4000:
            errors.append("Supplier codes JSON must be 4,000 characters or fewer.")
        elif raw_supplier_codes.strip():
            try:
                parsed_supplier_codes = json.loads(raw_supplier_codes)
                if not isinstance(parsed_supplier_codes, list) or len(parsed_supplier_codes) > 50:
                    raise ValueError
                seen_supplier_pairs = set()
                for entry in parsed_supplier_codes:
                    if not isinstance(entry, dict) or set(entry) != {"supplier", "code"}:
                        raise ValueError
                    supplier_name, supplier_code = entry["supplier"], entry["code"]
                    if not isinstance(supplier_name, str) or not supplier_name.strip() or len(supplier_name.strip()) > 200 or not isinstance(supplier_code, str):
                        raise ValueError
                    supplier = suppliers.get(supplier_name.strip().casefold())
                    if supplier is None:
                        errors.append(f"Active supplier '{supplier_name.strip()}' was not found in this organization.")
                        continue
                    try:
                        supplier_code = validate_code(supplier_code)
                    except ValueError as error:
                        errors.append(f"Supplier code for {supplier.name}: {error}")
                        continue
                    pair = (supplier.pk, supplier_code)
                    if pair in seen_supplier_pairs:
                        errors.append(f"Supplier code {supplier_code} is repeated for {supplier.name}.")
                        continue
                    if pair in existing_supplier_codes and existing_supplier_codes[pair] != getattr(existing_by_code.get(code), "pk", None):
                        errors.append(f"Supplier code {supplier_code} is already assigned for {supplier.name}; review the existing mapping.")
                        continue
                    previous_group = seen_supplier_codes.get(pair)
                    if previous_group is not None and previous_group != group_key:
                        errors.append(f"Supplier code {supplier_code} is repeated for {supplier.name} on another product row.")
                        continue
                    seen_supplier_codes[pair] = group_key
                    seen_supplier_pairs.add(pair)
                    supplier_codes.append({"supplier_id": supplier.pk, "supplier_name": supplier.name, "code": supplier_code})
            except (ValueError, TypeError, json.JSONDecodeError):
                errors.append('Supplier codes must be a JSON array of objects with exactly "supplier" and "code" string fields (up to 50 entries).')
        quantity_text = data.get("quantity", "0") or "0"
        try:
            if len(quantity_text) > 24:
                raise InvalidOperation
            quantity = Decimal(quantity_text)
            if not quantity.is_finite() or quantity < 0 or quantity.as_tuple().exponent < -3:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            quantity = Decimal("0")
            errors.append("Quantity must be zero or greater, with at most three decimal places.")
        if quantity > Decimal("999999999999999.999"):
            errors.append("Quantity is too large.")
        location_code = data.get("location_code", "").strip().upper()
        if len(location_code) > 24:
            errors.append("Location code must be 24 characters or fewer.")
            location_code = location_code[:24]
        location = locations.get(location_code) if location_code else None
        if quantity > 0 and location is None:
            errors.append("A valid active location_code is required when quantity is greater than zero.")
        if len(data.get("description", "")) > 10000:
            errors.append("Description must be 10,000 characters or fewer.")
        description = data.get("description", "")[:10000]
        unit = (data.get("unit", "each") or "each")[:24]
        if len(data.get("unit", "each")) > 24:
            errors.append("Unit must be 24 characters or fewer.")
        archived_text = data.get("is_archived", "false").strip().casefold()
        if archived_text in {"true", "yes", "1"}:
            is_archived = True
        elif archived_text in {"false", "no", "0", ""}:
            is_archived = False
        else:
            is_archived = False
            errors.append("is_archived must be true/false, yes/no, or 1/0.")
        supplier_identity = tuple(sorted((item["supplier_id"], item["code"]) for item in supplier_codes))
        identity = (category.pk if category else None, name.casefold(), tuple(sorted(set(aliases))), supplier_identity, unit, description, is_archived)
        group = product_groups.get(group_key)
        if code:
            seen = seen_codes.get(code)
            if code in existing_codes:
                errors.append(f"Stock code {code} is already used; review it instead of merging products.")
            elif seen is not None and (seen[0] != group_key or seen[1] != "primary"):
                errors.append(f"Stock code {code} is already used by another product row.")
            else:
                seen_codes[code] = (group_key, "primary")
        for alias in set(aliases):
            seen = seen_codes.get(alias)
            if alias in existing_codes:
                errors.append(f"Alternate code {alias} is already used; review it instead of merging products.")
            elif seen is not None and (seen[0] != group_key or seen[1] != "alias"):
                errors.append(f"Alternate code {alias} is already used by another product row.")
            else:
                seen_codes[alias] = (group_key, "alias")
        if group is None:
            product_groups[group_key] = {"identity": identity, "locations": set()}
        elif group["identity"] != identity:
            errors.append("Rows with the same primary stock code must have identical product details, alternate codes and supplier codes.")
        location_identity = location.pk if location else None
        group = product_groups[group_key]
        if location_identity in group["locations"]:
            errors.append("The same product and location appear more than once in this file.")
        group["locations"].add(location_identity)
        matched_product = existing_by_code.get(code) if code else None
        staged.append({"row_number": row_number, "data": {
            "product_name": name, "category_name": category.name if category else category_name,
            "category_id": category.pk if category else None,
            "stock_code": code, "alternate_codes": aliases, "supplier_codes": supplier_codes, "quantity": format(quantity, "f"),
            "location_code": location.code if location else location_code,
            "location_id": location.pk if location else None, "unit": (data.get("unit", "each") or "each")[:24],
            "description": description, "is_archived": is_archived, "group_key": group_key,
            "needs_category_setup": category is None,
            "needs_location_setup": quantity>0 and location is None,
            "matched_product": ({"id": matched_product.pk, "name": matched_product.name,
                "primary_code": matched_product.primary_code, "category": matched_product.category.name,
                "is_archived": matched_product.is_archived} if matched_product else None),
            "resolution": "create",
            # Keep original canonical text so a correction to one field cannot
            # accidentally erase another field's overlength validation error.
            "raw_values": {key: data.get(key, "") for key in (
                "product_name", "category", "stock_code", "alternate_codes", "supplier_codes", "unit",
                "description", "is_archived", "location_code", "quantity",
            )},
        }, "errors": errors})
    return staged

def _preserve_existing_code_resolutions(validated, rows):
    """Keep explicit exact-code choices when an unchanged preview is rechecked."""
    for prior,result in zip(rows,validated):
        resolution=prior.data.get("resolution")
        if resolution not in {"existing_opening_stock","existing_opening_stock_and_supplier_codes"}:
            continue
        old_match=prior.data.get("matched_product") or {}
        match=result["data"].get("matched_product") or {}
        code=prior.data.get("stock_code","")
        if not code or prior.data.get("stock_code")!=result["data"].get("stock_code") or match.get("id")!=old_match.get("id") or match.get("is_archived"):
            continue
        # Opening-stock reuse ignores catalogue fields. If an edited/revalidated
        # row changes any of them, require the manager to make that choice again.
        catalogue_fields=("product_name","category_id","alternate_codes","unit","description","is_archived")
        if any(prior.data.get(field)!=result["data"].get(field) for field in catalogue_fields):
            continue
        if resolution=="existing_opening_stock_and_supplier_codes":
            prior_refs={(item.get("supplier_id"),item.get("code")) for item in prior.data.get("supplier_codes",[])}
            current_refs={(item.get("supplier_id"),item.get("code")) for item in result["data"].get("supplier_codes",[])}
            if prior_refs!=current_refs or not current_refs:
                continue
        result["data"]["resolution"]=resolution
        collision=f"Stock code {code} is already used; review it instead of merging products."
        result["errors"]=[error for error in result["errors"] if error!=collision]
    return validated

def preview_import(*, organization, actor, uploaded_file, column_mapping=None):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise ImportValidationError("An active catalog manager membership is required.")
    content = uploaded_file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise ImportValidationError("Files must be 5 MB or smaller.")
    filename = PurePath(uploaded_file.name).name[:240]
    file_hash = hashlib.sha256(content).hexdigest()
    records = _read_records(content, filename, column_mapping=column_mapping)
    rows = _validate_records(organization, records)
    batch = ImportBatch.objects.create(organization=organization, created_by=actor, original_filename=filename, file_sha256=file_hash, row_count=len(rows))
    ImportRow.objects.bulk_create([ImportRow(batch=batch, row_number=row["row_number"], data=row["data"], errors=row["errors"]) for row in rows])
    return batch

@transaction.atomic
def use_existing_import_product(*, organization, actor, batch_id, row_id, apply_supplier_codes=False):
    """Direct an exact code group to an existing product and optionally apply mapped supplier codes."""
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise ImportValidationError("An active catalog manager membership is required.")
    batch = ImportBatch.objects.select_for_update().filter(organization=organization, pk=batch_id, status=ImportBatch.Status.PREVIEW).first()
    if batch is None:
        raise ImportValidationError("An editable import preview was not found.")
    rows = list(batch.rows.select_for_update().order_by("row_number"))
    target = next((row for row in rows if row.pk == row_id), None)
    if target is None:
        raise ImportValidationError("Import row was not found.")
    code = target.data.get("stock_code", "")
    code_row = ProductCode.objects.select_for_update(of=("self",)).select_related("product", "product__category").filter(
        organization=organization, code=code, product__organization=organization,
    ).first()
    if code_row is None:
        raise ImportValidationError("This stock code no longer matches an existing product. Upload a fresh preview.")
    product = code_row.product
    if product.is_archived:
        raise ImportValidationError("Archived products cannot receive opening stock from an import.")
    group_rows = [row for row in rows if row.data.get("group_key") == target.data.get("group_key")]
    if not group_rows:
        raise ImportValidationError("No matching import rows were found.")
    collision = f"Stock code {code} is already used; review it instead of merging products."
    for row in group_rows:
        if row.data.get("stock_code") != code or not any(error == collision for error in row.errors):
            raise ImportValidationError("This row group is not an exact existing-code conflict. Correct it or upload a fresh preview.")
        if apply_supplier_codes and (not row.data.get("supplier_codes") or row.data.get("supplier_codes")!=target.data.get("supplier_codes") or row.errors!=[collision]):
            raise ImportValidationError("Resolve every supplier-code validation error before applying references to the existing product.")
    for row in group_rows:
        row.data["resolution"] = "existing_opening_stock_and_supplier_codes" if apply_supplier_codes else "existing_opening_stock"
        row.data["matched_product"] = {"id": product.pk, "name": product.name,
            "primary_code": product.primary_code, "category": product.category.name, "is_archived": False}
        row.errors = [error for error in row.errors if error != collision]
    ImportRow.objects.bulk_update(group_rows, ("data", "errors"))
    return target


def _apply_supplier_codes_to_existing_import_product(*,organization,product_id,supplier_codes):
    """Attach reviewed codes without taking UPDATE locks in reverse of stock ledger order."""
    from catalog.models import Product
    from commerce.models import Party, SupplierProductCode
    product=Product.objects.filter(organization=organization,pk=product_id,is_archived=False).first()
    if product is None:
        raise ImportValidationError("The matched product was archived after review. Refresh the import preview.")
    supplier_ids={item["supplier_id"] for item in supplier_codes}
    suppliers={item.pk:item for item in Party.objects.select_for_update(of=("self",)).filter(
        organization=organization,pk__in=supplier_ids,kind=Party.Kind.SUPPLIER,is_archived=False).order_by("pk")}
    if suppliers.keys()!=supplier_ids:
        raise ImportValidationError("A supplier changed or was archived after preview. Refresh the import to review the conflict.")
    existing={(item.supplier_id,item.code):item.product_id for item in SupplierProductCode.objects.filter(
        organization=organization,supplier_id__in=supplier_ids,code__in={entry["code"] for entry in supplier_codes})}
    additions=[]
    for item in supplier_codes:
        pair=(item["supplier_id"],item["code"])
        current_product_id=existing.get(pair)
        if current_product_id==product_id:
            continue
        if current_product_id is not None:
            raise ImportValidationError("A supplier code was assigned to another product after preview. Refresh the import to review the conflict.")
        additions.append(SupplierProductCode(organization=organization,supplier=suppliers[item["supplier_id"]],product=product,code=item["code"]))
    if not additions:
        return
    try:
        with transaction.atomic():
            for item in additions:
                item.full_clean()
                item.save()
    except (IntegrityError,ValidationError) as error:
        raise ImportValidationError("A supplier code changed after preview. Refresh the import to review the conflict.") from error

@transaction.atomic
def commit_import(*, organization, actor, batch_id):
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise ImportValidationError("An active catalog manager membership is required.")
    batch = ImportBatch.objects.select_for_update().filter(organization=organization, pk=batch_id).first()
    if batch is None:
        raise ImportValidationError("Import preview was not found.")
    if batch.status == ImportBatch.Status.COMPLETED:
        return batch, False
    rows = list(batch.rows.select_for_update().order_by("row_number"))
    if any(row.errors for row in rows):
        raise ImportValidationError("Resolve all row errors in a new preview before committing.")
    from catalog.services import create_product
    from inventory.models import StockTransaction
    from inventory.services import apply_stock_transaction, StockError

    category_ids = {row.data.get("category_id") for row in rows}
    location_ids = {row.data.get("location_id") for row in rows if row.data.get("location_id")}
    categories = {item.pk: item for item in Category.objects.filter(organization=organization, pk__in=category_ids)}
    locations = {item.pk: item for item in StockLocation.objects.filter(organization=organization, is_active=True, pk__in=location_ids)}
    groups = {}
    for row in rows:
        groups.setdefault(row.data["group_key"], []).append(row)
    for group_rows in groups.values():
        data = group_rows[0].data
        if data.get("resolution") in {"existing_opening_stock","existing_opening_stock_and_supplier_codes"}:
            product_id = data.get("matched_product", {}).get("id")
            from catalog.models import Product
            product = Product.objects.filter(organization=organization, pk=product_id, is_archived=False).first()
            # Lock only the code row. A balance write locks stock first and then
            # needs a Product FK key-share while writing its ledger movement.
            # Locking Product here before the balance would invert that order.
            code_row = ProductCode.objects.select_for_update(of=("self",)).filter(organization=organization, product_id=product_id, code=data["stock_code"]).first()
            if product is None or code_row is None:
                raise ImportValidationError("The matched product or stock code changed after review. Refresh the import preview.")
        else:
            category = categories.get(data.get("category_id"))
            if category is None:
                raise ImportValidationError("A category changed after preview. Upload the file again for a fresh preview.")
            try:
                product = create_product(organization=organization, actor=actor, category=category, name=data["product_name"], existing_code=data["stock_code"], alternate_codes=data["alternate_codes"], unit=data["unit"], description=data["description"])
                from commerce.sourcing import add_supplier_product_code
                for supplier_code in data.get("supplier_codes", []):
                    try:
                        add_supplier_product_code(organization=organization, actor=actor, product_id=product.pk,
                            supplier_id=supplier_code["supplier_id"], code=supplier_code["code"])
                    except (IntegrityError, ValueError, ValidationError) as error:
                        raise ImportValidationError("A supplier code or supplier changed after preview. Refresh the import to review the conflict.") from error
            except (CodeConflict, IntegrityError, ValueError) as error:
                # The outer transaction rolls back every earlier row and the batch status.
                raise ImportValidationError("A product code changed after preview. Upload the file again to review the conflict.") from error
        for row in group_rows:
            quantity = Decimal(row.data["quantity"])
            location = locations.get(row.data.get("location_id")) if row.data.get("location_id") else None
            if quantity > 0 and location is None:
                raise ImportValidationError("A stock location changed after preview. Upload the file again for a fresh preview.")
            if quantity > 0:
                try:
                    apply_stock_transaction(organization=organization, actor=actor, product_id=product.pk, kind=StockTransaction.Kind.RECEIVE, changes=[(location, quantity)], reason=f"Opening stock import: {batch.original_filename}"[:240], idempotency_key=uuid.uuid5(batch.pk, str(row.row_number)), expected_unit=data["unit"])
                except StockError as error:
                    if "unit changed" in str(error):
                        raise ImportValidationError("The matched product's unit changed after review. Refresh the import preview and confirm its unit before applying opening stock.") from error
                    raise
        if data.get("resolution")=="existing_opening_stock_and_supplier_codes":
            _apply_supplier_codes_to_existing_import_product(organization=organization,product_id=product.pk,
                supplier_codes=data.get("supplier_codes",[]))
        if data["is_archived"] and data.get("resolution") not in {"existing_opening_stock","existing_opening_stock_and_supplier_codes"}:
            product.is_archived = True
            product.save(update_fields=("is_archived", "updated_at"))
    batch.status = ImportBatch.Status.COMPLETED
    batch.completed_at = timezone.now()
    batch.save(update_fields=("status", "completed_at"))
    return batch, True


@transaction.atomic
def revalidate_import_batch(*, organization, actor, batch_id):
    """Refresh staged validation after the user creates missing tenant setup."""
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise ImportValidationError("An active catalog manager membership is required.")
    batch=ImportBatch.objects.select_for_update().filter(organization=organization,pk=batch_id,status=ImportBatch.Status.PREVIEW).first()
    if batch is None:
        raise ImportValidationError("An editable import preview was not found.")
    rows=list(batch.rows.select_for_update().order_by("row_number"))
    if any(row.errors and not isinstance(row.data.get("raw_values"),dict) for row in rows):
        raise ImportValidationError("This older preview cannot be rechecked safely. Upload the original file again.")
    records=[]
    for row in rows:
        data=row.data
        records.append(data.get("raw_values") if isinstance(data.get("raw_values"),dict) else {
            "product_name":data.get("product_name",""),"category":data.get("category_name",""),
            "stock_code":data.get("stock_code",""),"alternate_codes":"|".join(data.get("alternate_codes",[])),
            "supplier_codes":json.dumps([{"supplier":item.get("supplier_name", ""),"code":item.get("code", "")} for item in data.get("supplier_codes", [])]),
            "unit":data.get("unit","each"),"description":data.get("description",""),
            "is_archived":"true" if data.get("is_archived") else "false",
            "location_code":data.get("location_code",""),"quantity":data.get("quantity","0"),
        })
    validated=_preserve_existing_code_resolutions(
        _validate_records(organization,records,row_numbers=[row.row_number for row in rows]),rows)
    for row,result in zip(rows,validated):
        row.data=result["data"]
        row.errors=result["errors"]
    ImportRow.objects.bulk_update(rows,("data","errors"))
    return sum(bool(row["errors"]) for row in validated)


@transaction.atomic
def correct_import_row(*, organization, actor, batch_id, row_id, values):
    """Correct one staged row, then recalculate validation for the whole batch."""
    roles = (Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER)
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=roles).exists():
        raise ImportValidationError("An active catalog manager membership is required.")
    batch = ImportBatch.objects.select_for_update().filter(organization=organization, pk=batch_id).first()
    if batch is None:
        raise ImportValidationError("Import preview was not found.")
    if batch.status != ImportBatch.Status.PREVIEW:
        raise ImportValidationError("Completed imports cannot be changed.")
    rows = list(batch.rows.select_for_update().order_by("row_number"))
    target = next((row for row in rows if row.pk == row_id), None)
    if target is None:
        raise ImportValidationError("Import row was not found.")
    if any(row.errors and not isinstance(row.data.get("raw_values"), dict) for row in rows):
        raise ImportValidationError("This older preview cannot be corrected safely. Upload the original file again for a fresh preview.")

    records = []
    for row in rows:
        data = row.data
        raw_values = data.get("raw_values")
        records.append(raw_values if isinstance(raw_values, dict) else {
            "product_name": data.get("product_name", ""),
            "category": data.get("category_name", ""),
            "stock_code": data.get("stock_code", ""),
            "alternate_codes": "|".join(data.get("alternate_codes", [])),
            "supplier_codes": json.dumps([{"supplier":item.get("supplier_name", ""),"code":item.get("code", "")} for item in data.get("supplier_codes", [])]),
            "unit": data.get("unit", "each"),
            "description": data.get("description", ""),
            "is_archived": "true" if data.get("is_archived") else "false",
            "location_code": data.get("location_code", ""),
            "quantity": data.get("quantity", "0"),
        })
    records[rows.index(target)] = values
    validated = _preserve_existing_code_resolutions(
        _validate_records(organization, records, row_numbers=[row.row_number for row in rows]),rows)
    for row, result in zip(rows, validated):
        row.data = result["data"]
        row.errors = result["errors"]
    ImportRow.objects.bulk_update(rows, ("data", "errors"))
    return target

def csv_safe(value):
    text = str(value if value is not None else "")
    if text.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text
