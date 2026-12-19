import csv
from django.contrib import messages
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import get_valid_filename
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from accounts.services import WRITE_ROLES, membership_required
from catalog.models import Product
from .forms import ImportUploadForm
from .models import ImportBatch
from .services import ImportValidationError, commit_import, csv_safe, preview_import

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def import_upload(request):
    form = ImportUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            batch = preview_import(organization=request.membership.organization, actor=request.user, uploaded_file=form.cleaned_data["file"])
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
@require_POST
def import_commit(request, batch_id):
    try:
        batch, created = commit_import(organization=request.membership.organization, actor=request.user, batch_id=batch_id)
    except ImportValidationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Import completed." if created else "This import was already completed; no duplicate rows were added.")
    return redirect("import_detail", batch_id=batch_id)

class Echo:
    def write(self, value):
        return value

@membership_required()
@require_GET
def export_products(request):
    organization = request.membership.organization
    products = Product.objects.filter(organization=organization).select_related("category").prefetch_related("codes", "balances__location").order_by("name").iterator(chunk_size=300)
    writer = csv.writer(Echo())
    def rows():
        yield writer.writerow(("product_name", "category", "stock_code", "alternate_codes", "unit", "description", "is_archived", "location_code", "quantity"))
        for product in products:
            aliases = "|".join(code.code for code in product.codes.all() if not code.is_primary)
            balances = list(product.balances.all())
            export_balances = balances or [None]
            for balance in export_balances:
                values = [product.name, product.category.name, product.primary_code, aliases, product.unit, product.description, product.is_archived,
                          balance.location.code if balance else "", balance.on_hand if balance else "0"]
                yield writer.writerow([csv_safe(value) for value in values])
    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{get_valid_filename(organization.slug)}-stock-export.csv"'
    response["X-Content-Type-Options"] = "nosniff"
    return response

@membership_required()
@require_GET
def import_template(request):
    response = StreamingHttpResponse(["product_name,category,stock_code,alternate_codes,unit,description,is_archived,location_code,quantity\r\n"], content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="stocksystem-import-template.csv"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
