import csv
import json
from django.contrib import messages
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import get_valid_filename
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from accounts.services import WRITE_ROLES, membership_required
from catalog.models import Product
from .forms import (ImportRowCorrectionForm, ImportUploadForm,
                    QuoteHistoryImportConfirmForm, QuoteHistoryImportUploadForm,
                    SalesOrderImportConfirmForm, SalesOrderImportUploadForm)
from .models import ImportBatch, ImportRow, QuoteHistoryImportBatch, SalesOrderImportBatch
from .services import ImportValidationError, commit_import, correct_import_row, csv_safe, preview_import, revalidate_import_batch, use_existing_import_product
from .models import PurchaseOrderImportBatch
from .purchase_order_import import PurchaseOrderImportError, stage_purchase_order_import, commit_purchase_order_import
from .quote_history import QuoteHistoryImportError, stage_quote_history_import, commit_quote_history_import
from .sales_order_import import SalesOrderImportError, stage_sales_order_import, commit_sales_order_import

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def import_upload(request):
    form = ImportUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        column_mapping = {
            field: form.cleaned_data[f"source_{field}"]
            for field in (
                "product_name", "category", "stock_code", "alternate_codes", "supplier_codes", "unit",
                "description", "is_archived", "location_code", "quantity",
            ) if form.cleaned_data.get(f"source_{field}")
        }
        try:
            batch = preview_import(organization=request.membership.organization, actor=request.user, uploaded_file=form.cleaned_data["file"], column_mapping=column_mapping)
        except ImportValidationError as error:
            form.add_error("file", str(error))
        else:
            return redirect("import_detail", batch_id=batch.pk)
    batches = ImportBatch.objects.filter(organization=request.membership.organization)[:10]
    return render(request, "imports/upload.html", {"form": form, "batches": batches})

@membership_required()
@require_GET
def import_detail(request, batch_id):
    batch = get_object_or_404(ImportBatch.objects.prefetch_related("rows"), organization=request.membership.organization, pk=batch_id)
    return render(request, "imports/detail.html", {"batch": batch})

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def import_row_edit(request, batch_id, row_id):
    organization = request.membership.organization
    batch = get_object_or_404(ImportBatch, organization=organization, pk=batch_id)
    row = get_object_or_404(ImportRow, batch=batch, pk=row_id)
    data = row.data
    raw_values = data.get("raw_values") if isinstance(data.get("raw_values"), dict) else {}
    archived_value = str(raw_values.get("is_archived", "true" if data.get("is_archived") else "false")).strip().casefold()
    if archived_value in {"true", "yes", "1"}:
        archived_choice = "true"
    elif archived_value in {"false", "no", "0", ""}:
        archived_choice = "false"
    else:
        archived_choice = ""
    initial = {
        "product_name": raw_values.get("product_name", data.get("product_name", "")),
        "category": raw_values.get("category", data.get("category_name", "")),
        "stock_code": raw_values.get("stock_code", data.get("stock_code", "")),
        "alternate_codes": raw_values.get("alternate_codes", "|".join(data.get("alternate_codes", []))),
        "supplier_codes": raw_values.get("supplier_codes", json.dumps([{"supplier": item.get("supplier_name", ""), "code": item.get("code", "")} for item in data.get("supplier_codes", [])], ensure_ascii=False)),
        "unit": raw_values.get("unit", data.get("unit", "each")),
        "description": raw_values.get("description", data.get("description", "")),
        "is_archived": archived_choice,
        "location_code": raw_values.get("location_code", data.get("location_code", "")),
        "quantity": raw_values.get("quantity", data.get("quantity", "0")),
    }
    form = ImportRowCorrectionForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            correct_import_row(organization=organization, actor=request.user, batch_id=batch.pk, row_id=row.pk, values=form.cleaned_data)
        except ImportValidationError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Row saved. Every row in the preview was checked again.")
            return redirect("import_detail", batch_id=batch.pk)
    return render(request, "imports/row_edit.html", {"batch": batch, "row": row, "form": form})

@membership_required(WRITE_ROLES)
@require_POST
def import_use_existing(request, batch_id, row_id):
    apply_supplier_codes=request.POST.get("apply_supplier_codes")=="1"
    try:
        use_existing_import_product(organization=request.membership.organization, actor=request.user, batch_id=batch_id, row_id=row_id,
            apply_supplier_codes=apply_supplier_codes)
    except ImportValidationError as error:
        messages.error(request, str(error))
    else:
        if apply_supplier_codes:
            messages.success(request,"Rows linked to that exact product will add the reviewed supplier references and opening stock. Other product details and codes will not be changed.")
        else:
            messages.success(request, "Rows linked to that exact code will add opening stock only. Product details and codes will not be changed.")
    return redirect("import_detail", batch_id=batch_id)

@membership_required(WRITE_ROLES)
@require_POST
def import_commit(request, batch_id):
    try:
        batch, created = commit_import(organization=request.membership.organization, actor=request.user, batch_id=batch_id)
    except ImportValidationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Import completed." if created else "This import was already completed; no duplicate rows were added.")
    return redirect("import_detail", batch_id=batch_id)

@membership_required(WRITE_ROLES)
@require_POST
def import_revalidate(request,batch_id):
    try:
        errors=revalidate_import_batch(organization=request.membership.organization,actor=request.user,batch_id=batch_id)
    except ImportValidationError as error:
        messages.error(request,str(error))
    else:
        messages.success(request,"Import rows checked again." if errors==0 else f"Import rows checked again. {errors} row(s) still need attention.")
    return redirect("import_detail",batch_id=batch_id)

class Echo:
    def write(self, value):
        return value

@membership_required()
@require_GET
def export_products(request):
    from django.db.models import Prefetch
    from commerce.models import Party, SupplierProductCode
    organization = request.membership.organization
    supplier_codes=SupplierProductCode.objects.filter(organization=organization,
        supplier__organization=organization,supplier__kind=Party.Kind.SUPPLIER).select_related("supplier").order_by("supplier__name","code")
    products = Product.objects.filter(organization=organization).select_related("category").prefetch_related(
        "codes","balances__location",Prefetch("supplier_codes",queryset=supplier_codes)).order_by("name").iterator(chunk_size=300)
    writer = csv.writer(Echo())
    def rows():
        yield writer.writerow(("product_name", "category", "stock_code", "alternate_codes", "supplier_codes", "unit", "description", "is_archived", "location_code", "quantity"))
        for product in products:
            aliases = "|".join(code.code for code in product.codes.all() if not code.is_primary)
            supplier_codes=json.dumps([{"supplier":item.supplier.name,"code":item.code} for item in product.supplier_codes.all()],ensure_ascii=False,separators=(",",":"))
            balances = list(product.balances.all())
            export_balances = balances or [None]
            for balance in export_balances:
                values = [product.name, product.category.name, product.primary_code, aliases, supplier_codes, product.unit, product.description, product.is_archived,
                          balance.location.code if balance else "", balance.on_hand if balance else "0"]
                yield writer.writerow([csv_safe(value) for value in values])
    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{get_valid_filename(organization.slug)}-stock-export.csv"'
    response["X-Content-Type-Options"] = "nosniff"
    return response

@membership_required()
@require_GET
def import_template(request):
    response = StreamingHttpResponse(["product_name,category,stock_code,alternate_codes,supplier_codes,unit,description,is_archived,location_code,quantity\r\n"], content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="stocksystem-import-template.csv"'
    response["X-Content-Type-Options"] = "nosniff"
    return response

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def purchase_order_import_upload(request):
    error = ""
    if request.method == "POST":
        uploaded = request.FILES.get("file")
        if not uploaded:
            error = "Choose a commercial purchase order CSV export."
        else:
            try:
                batch = stage_purchase_order_import(organization=request.membership.organization, actor=request.user, uploaded_file=uploaded)
            except PurchaseOrderImportError as exc:
                error = str(exc)
            else:
                return redirect("purchase_order_import_detail", batch_id=batch.pk)
    batches = PurchaseOrderImportBatch.objects.filter(organization=request.membership.organization)[:10]
    return render(request, "imports/purchase_order_upload.html", {"error": error, "batches": batches})

@membership_required()
@require_GET
def purchase_order_import_detail(request, batch_id):
    batch = get_object_or_404(PurchaseOrderImportBatch, organization=request.membership.organization, pk=batch_id)
    return render(request, "imports/purchase_order_detail.html", {"batch": batch})

@membership_required(WRITE_ROLES)
@require_POST
def purchase_order_import_commit(request, batch_id):
    get_object_or_404(PurchaseOrderImportBatch, organization=request.membership.organization, pk=batch_id)
    try:
        batch, created = commit_purchase_order_import(organization=request.membership.organization, actor=request.user, batch_id=batch_id)
    except PurchaseOrderImportError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Draft purchase orders created. They have no inbound or stock effect until approved." if created else "This import was already completed; no duplicate orders were created.")
    return redirect("purchase_order_import_detail", batch_id=batch_id)


@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def quote_history_import_upload(request):
    form = QuoteHistoryImportUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            batch = stage_quote_history_import(
                organization=request.membership.organization, actor=request.user,
                uploaded_file=form.cleaned_data["file"],
                source_workspace_key=form.cleaned_data["source_workspace_key"],
            )
        except QuoteHistoryImportError as error:
            form.add_error("file", str(error))
        else:
            return redirect("quote_history_import_detail", batch_id=batch.pk)
    batches = QuoteHistoryImportBatch.objects.filter(organization=request.membership.organization)[:10]
    return render(request, "imports/quote_history_upload.html", {"form": form, "batches": batches})


@membership_required()
@require_GET
def quote_history_import_detail(request, batch_id):
    batch = get_object_or_404(
        QuoteHistoryImportBatch, organization=request.membership.organization, pk=batch_id,
    )
    confirm_form = QuoteHistoryImportConfirmForm()
    return render(request, "imports/quote_history_detail.html", {"batch": batch, "confirm_form": confirm_form})


@membership_required(WRITE_ROLES)
@require_POST
def quote_history_import_commit(request, batch_id):
    form = QuoteHistoryImportConfirmForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Confirm source authority before committing the quotation history import.")
        return redirect("quote_history_import_detail", batch_id=batch_id)
    try:
        batch, created = commit_quote_history_import(
            organization=request.membership.organization, actor=request.user,
            batch_id=batch_id, source_confirmed=form.cleaned_data["confirm_source"],
        )
    except QuoteHistoryImportError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Quotation history imported. No stock, order, or message was created." if created
            else "This quotation import was already completed; no duplicates were added.")
    return redirect("quote_history_import_detail", batch_id=batch_id)


@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def sales_order_import_upload(request):
    form = SalesOrderImportUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            batch = stage_sales_order_import(
                organization=request.membership.organization, actor=request.user,
                uploaded_file=form.cleaned_data["file"],
                source_workspace_key=form.cleaned_data["source_workspace_key"],
            )
        except SalesOrderImportError as error:
            form.add_error("file", str(error))
        else:
            return redirect("sales_order_import_detail", batch_id=batch.pk)
    batches = SalesOrderImportBatch.objects.filter(organization=request.membership.organization)[:10]
    return render(request, "imports/sales_order_upload.html", {"form": form, "batches": batches})


@membership_required()
@require_GET
def sales_order_import_detail(request, batch_id):
    batch = get_object_or_404(SalesOrderImportBatch, organization=request.membership.organization, pk=batch_id)
    return render(request, "imports/sales_order_detail.html", {
        "batch": batch, "confirm_form": SalesOrderImportConfirmForm(),
    })


@membership_required(WRITE_ROLES)
@require_POST
def sales_order_import_commit(request, batch_id):
    form = SalesOrderImportConfirmForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Confirm source authority before committing the sales-order migration.")
        return redirect("sales_order_import_detail", batch_id=batch_id)
    try:
        batch, created = commit_sales_order_import(
            organization=request.membership.organization, actor=request.user,
            batch_id=batch_id, source_confirmed=form.cleaned_data["confirm_source"],
        )
    except SalesOrderImportError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Imported orders are drafts with no stock reservations. Review and activate each order separately." if created
            else "This sales-order import was already completed; no duplicates were added.")
    return redirect("sales_order_import_detail", batch_id=batch_id)
