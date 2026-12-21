from decimal import Decimal
import csv
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.db.models import Q, Count, Prefetch, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from accounts.services import WRITE_ROLES, STOCK_ROLES, membership_required
from catalog.models import ProductCode
from inventory.models import StockReservation
from inventory.services import StockError
from .forms import PartyForm, PartyImportUploadForm, SalesOrderForm, DispatchForm, BulkLineQuantityForm, QuoteForm, QuoteConvertForm, PurchaseOrderForm, PurchaseOrderExpectedDeliveryDateForm, ReceiveForm, SalesEnquiryForm, SalesEnquiryManageForm, SalesInvoiceSettingsForm, InvoicePaymentForm
from .models import Party, Quote, SalesOrder, SalesOrderLine, DispatchRequest, PurchaseOrder, PurchaseOrderLine, SalesEnquiry, SalesInvoice, SalesInvoiceSettings, InvoicePaymentRecord
from .services import CommerceError, create_order, activate_imported_sales_order, cancel_order, dispatch_order, create_quote, update_sales_enquiry, accept_quote, mark_quote_sent, convert_quote_to_order, create_purchase_order, approve_purchase_order, receive_purchase_order, create_invoice_draft, issue_sales_invoice, cancel_sales_invoice_draft, record_invoice_payment

class _CsvEcho:
    def write(self,value):
        return value

@membership_required()
@require_GET
def commercial_records_export(request,kind):
    """Stream one type of this tenant's saved commercial documents and lines."""
    from django.utils.text import slugify
    from .reporting import COMMERCIAL_EXPORT_COLUMNS, commercial_export_rows
    if kind not in {"quotes","orders","purchase-orders","returns","supplier-returns","deliveries"}:
        raise Http404
    organization=request.membership.organization
    writer=csv.writer(_CsvEcho())
    def rows():
        from imports.services import csv_safe
        yield writer.writerow(COMMERCIAL_EXPORT_COLUMNS)
        for values in commercial_export_rows(organization,kind):
            safe=[]
            for value in values:
                # Amount and quantity fields are numeric and must remain usable as numbers.
                if isinstance(value,(int,Decimal)):
                    safe.append(value)
                else:
                    safe.append(csv_safe(value))
            yield writer.writerow(safe)
    response=StreamingHttpResponse(rows(),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="{slugify(organization.name) or "workspace"}-{kind}.csv"'
    response["X-Content-Type-Options"]="nosniff"
    response["Cache-Control"]="private, no-store"
    return response

def _party_urls(kind):
    return ("customer_list", "customer_create", "customer_edit") if kind == Party.Kind.CUSTOMER else ("supplier_list", "supplier_create", "supplier_edit")

def _page_links(request,page):
    links=[]
    for direction in ("previous","next"):
        if (direction=="previous" and not page.has_previous()) or (direction=="next" and not page.has_next()):
            links.append(""); continue
        params=request.GET.copy()
        params["page"]=page.previous_page_number() if direction=="previous" else page.next_page_number()
        links.append(f"{request.path}?{params.urlencode()}")
    return links

@membership_required()
def party_list(request,kind):
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    name,create_name,_=_party_urls(kind)
    query=request.GET.get("q","")[:120]
    parties=Party.objects.filter(organization=request.membership.organization,kind=kind)
    if query:
        parties=parties.filter(Q(name__icontains=query)|Q(email__icontains=query)|Q(phone__icontains=query))
    page=Paginator(parties.order_by("is_archived","name","pk"),50).get_page(request.GET.get("page"))
    previous_url,next_url=_page_links(request,page)
    return render(request,"commerce/party_list.html",{"parties":page,"page_obj":page,"previous_url":previous_url,"next_url":next_url,"query":query,"kind":kind,"title":"Customers" if kind==Party.Kind.CUSTOMER else "Suppliers","create_url":create_name})

@membership_required()
def party_export(request,kind):
    from django.utils.text import slugify
    from .reporting import party_directory_csv
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    response=HttpResponse(party_directory_csv(request.membership.organization,kind),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="{slugify(request.membership.organization.name) or "workspace"}-{kind}s.csv"'
    response["X-Content-Type-Options"]="nosniff"
    response["Cache-Control"]="private, no-store"
    return response

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def party_import_upload(request,kind):
    from .party_imports import create_party_import_preview
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    form=PartyImportUploadForm(request.POST or None,request.FILES or None)
    if request.method=="POST" and form.is_valid():
        uploaded=form.cleaned_data["file"]
        from .party_imports import MAX_PARTY_IMPORT_BYTES
        if uploaded.size>MAX_PARTY_IMPORT_BYTES:
            form.add_error("file","CSV files can be no larger than 5 MB.")
            return render(request,"commerce/party_import_upload.html",{"form":form,"kind":kind,"title":"Customers" if kind==Party.Kind.CUSTOMER else "Suppliers"})
        try:
            batch=create_party_import_preview(organization=request.membership.organization,actor=request.user,kind=kind,
                content=uploaded.read(),file_name=uploaded.name)
        except CommerceError as error:
            form.add_error("file",str(error))
        else:
            return redirect("party_import_detail",batch_id=batch.pk)
    return render(request,"commerce/party_import_upload.html",{"form":form,"kind":kind,"title":"Customers" if kind==Party.Kind.CUSTOMER else "Suppliers"})

@membership_required(WRITE_ROLES)
@never_cache
def party_import_detail(request,batch_id):
    from .models import PartyImportBatch
    batch=get_object_or_404(PartyImportBatch,organization=request.membership.organization,pk=batch_id)
    errors=sum(bool(row.get("errors")) for row in batch.rows)
    return render(request,"commerce/party_import_detail.html",{"batch":batch,"errors":errors,"valid_count":len(batch.rows)-errors})

@membership_required(WRITE_ROLES)
@require_POST
def party_import_commit(request,batch_id):
    from .party_imports import commit_party_import
    from .models import PartyImportBatch
    try:
        batch,created=commit_party_import(organization=request.membership.organization,actor=request.user,batch_id=batch_id)
    except CommerceError as error:
        messages.error(request,str(error))
    else:
        if created:
            messages.success(request,"Contacts imported.")
        elif batch.status==PartyImportBatch.Status.EXPIRED:
            messages.warning(request,"This preview expired and its staged contact data was cleared. Upload the CSV again to import.")
        else:
            messages.success(request,"This contact import was already completed; no duplicates were created.")
    return redirect("party_import_detail",batch_id=batch_id)

@membership_required(WRITE_ROLES)
@require_POST
def party_import_discard(request,batch_id):
    from .party_imports import discard_party_import
    try:
        batch=discard_party_import(organization=request.membership.organization,actor=request.user,batch_id=batch_id)
    except CommerceError as error:
        messages.error(request,str(error))
        return redirect("party_import_detail",batch_id=batch_id)
    messages.success(request,"Import preview discarded and staged contact data cleared.")
    return redirect("customer_list" if batch.kind==Party.Kind.CUSTOMER else "supplier_list")

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def party_create(request,kind):
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    list_name,_,_=_party_urls(kind)
    form=PartyForm(request.POST or None,organization=request.membership.organization,kind=kind)
    if request.method=="POST" and form.is_valid():
        try: form.save()
        except IntegrityError: form.add_error("name","A record with this name, ignoring letter case, already exists in this workspace.")
        else:
            messages.success(request,"Customer added." if kind==Party.Kind.CUSTOMER else "Supplier added.")
            return redirect(list_name)
    heading="Add customer" if kind==Party.Kind.CUSTOMER else "Add supplier"
    return render(request,"commerce/party_form.html",{"form":form,"heading":heading,"list_url":list_name})

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def party_edit(request,kind,party_id):
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    list_name,_,edit_name=_party_urls(kind)
    organization=request.membership.organization
    party=get_object_or_404(Party,organization=organization,kind=kind,pk=party_id)
    form=PartyForm(request.POST or None,instance=party,organization=organization,kind=kind)
    if request.method=="POST" and form.is_valid():
        try: form.save()
        except IntegrityError: form.add_error("name","A record with this name, ignoring letter case, already exists in this workspace.")
        else:
            messages.success(request,"Record updated.")
            return redirect(list_name)
    return render(request,"commerce/party_form.html",{"form":form,"heading":"Edit record","list_url":list_name,"party":party})

@membership_required(WRITE_ROLES)
@require_POST
def party_archive(request,kind,party_id):
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    list_name,_,_=_party_urls(kind)
    party=get_object_or_404(Party,organization=request.membership.organization,kind=kind,pk=party_id)
    party.is_archived=True; party.save(update_fields=("is_archived",))
    messages.success(request,"Record archived. Existing transaction history is retained.")
    return redirect(list_name)

@membership_required(WRITE_ROLES)
@require_POST
def party_restore(request,kind,party_id):
    if kind not in Party.Kind.values:
        from django.http import Http404
        raise Http404
    list_name,_,_=_party_urls(kind)
    party=get_object_or_404(Party,organization=request.membership.organization,kind=kind,pk=party_id)
    party.is_archived=False; party.save(update_fields=("is_archived",))
    messages.success(request,"Record restored.")
    return redirect(list_name)

@membership_required()
def order_list(request):
    organization=request.membership.organization
    qs=SalesOrder.objects.filter(organization=organization).select_related("customer","location").prefetch_related(
        Prefetch("lines",queryset=SalesOrderLine.objects.filter(product__organization=organization).select_related("product").order_by("pk")),
        Prefetch("stock_reservations",queryset=StockReservation.objects.filter(organization=organization,
            product__organization=organization).select_related("product")),
    ).order_by("-created_at")
    page=Paginator(qs,50).get_page(request.GET.get("page"))
    for order in page:
        reservations={item.product_id:item for item in order.stock_reservations.all()}
        progress=[]
        for line in order.lines.all():
            reservation=reservations.get(line.product_id)
            fulfilled=reservation.quantity_fulfilled if reservation else Decimal("0.000")
            if reservation is None:
                status="Not reserved"
            elif fulfilled>=line.quantity:
                status="Fully dispatched"
            elif order.status==SalesOrder.Status.CANCELLED:
                status="Partially dispatched; remainder released" if fulfilled>0 else "Cancelled before dispatch"
            elif fulfilled>0:
                status="Partially dispatched"
            else:
                status="Awaiting dispatch"
            progress.append({"line":line,"fulfilled":fulfilled,"status":status})
        order.dispatch_progress=progress
    previous_url,next_url=_page_links(request,page)
    return render(request,"commerce/order_list.html",{"orders":page,"page_obj":page,"previous_url":previous_url,"next_url":next_url})

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def order_create(request):
    org=request.membership.organization
    source_id=request.POST.get("copy_from") if request.method=="POST" else request.GET.get("copy_from")
    copy_source=get_object_or_404(SalesOrder.objects.filter(organization=org).select_related("customer","location"),pk=source_id) if source_id else None
    initial={}
    copy_warning=""
    if copy_source:
        source_lines=list(copy_source.lines.select_related("product").order_by("pk"))
        unavailable=(len(source_lines)<1 or len(source_lines)>5 or copy_source.customer.is_archived or
            not copy_source.location.is_active or any(line.product.is_archived for line in source_lines))
        if unavailable:
            copy_warning=(f"Order #{copy_source.pk} cannot be copied automatically because it has no lines, more than five lines, "
                "or an archived customer, location, or product. No lines were silently omitted; start a regular order and choose active records.")
        else:
            copy_warning=(f"Prefilled from order #{copy_source.pk}. Review the customer, location, quantities and prior entered prices before creating this new order. "
                "Currency and tax are not configured.")
            if request.method=="GET":
                initial={"customer":copy_source.customer_id,"location":copy_source.location_id}
                for index,line in enumerate(source_lines,1):
                    suffix="" if index==1 else f"_{index}"
                    initial[f"product{suffix}"]=line.product_id
                    initial[f"quantity{suffix}"]=format(line.quantity,"f")
                    initial[f"unit_price{suffix}"]=format(line.unit_price,"f")
    form=SalesOrderForm(request.POST or None,organization=org,initial=initial)
    if request.method=="POST" and form.is_valid():
        d=form.cleaned_data
        try: order=create_order(organization=org,actor=request.user,customer=d["customer"],location=d["location"],lines=d["lines"],expected_units=d["expected_units"])
        except (CommerceError,StockError) as exc: form.add_error(None,str(exc))
        else: messages.success(request,"Order created and available stock reserved."); return redirect("order_detail",order_id=order.pk)
    return render(request,"commerce/order_form.html",{"form":form,"copy_source":copy_source,"copy_warning":copy_warning})

@membership_required()
def order_detail(request,order_id):
    org=request.membership.organization
    order=get_object_or_404(SalesOrder.objects.filter(organization=org).select_related("customer","location"),pk=order_id)
    lines=order.lines.select_related("product").prefetch_related("product__codes").all()
    reservations=StockReservation.objects.filter(sales_order=order).select_related("product")
    dispatches=DispatchRequest.objects.filter(organization=org,sales_order=order).annotate(line_count=Count("lines")).order_by("-created_at")
    invoices=order.invoices.prefetch_related("lines","payment_records")
    return render(request,"commerce/order_detail.html",{"order":order,"lines":lines,"reservations":reservations,"dispatches":dispatches,"invoices":invoices})

@membership_required(WRITE_ROLES)
@require_POST
def invoice_create_from_order(request,order_id):
    try: invoice=create_invoice_draft(organization=request.membership.organization,actor=request.user,order_id=order_id,
        currency_confirmed=request.POST.get("confirm_currency")=="on")
    except CommerceError as error:
        messages.error(request,str(error)); return redirect("order_detail",order_id=order_id)
    messages.success(request,"Draft invoice prepared from dispatched quantities. Review it before issuing.")
    return redirect("sales_invoice_detail",invoice_id=invoice.pk)

@membership_required(WRITE_ROLES)
@require_POST
def sales_invoice_issue(request,invoice_id):
    try: invoice=issue_sales_invoice(organization=request.membership.organization,actor=request.user,invoice_id=invoice_id)
    except CommerceError as error: messages.error(request,str(error))
    else: messages.success(request,f"Invoice {invoice.invoice_number} issued.")
    return redirect("sales_invoice_detail",invoice_id=invoice_id)

@membership_required(WRITE_ROLES)
@require_POST
def sales_invoice_cancel(request,invoice_id):
    try: cancel_sales_invoice_draft(organization=request.membership.organization,actor=request.user,invoice_id=invoice_id)
    except CommerceError as error: messages.error(request,str(error))
    else: messages.success(request,"Draft invoice cancelled.")
    return redirect("sales_invoice_detail",invoice_id=invoice_id)

@membership_required()
def sales_invoice_list(request):
    invoices=SalesInvoice.objects.filter(organization=request.membership.organization).select_related("sales_order")
    return render(request,"commerce/invoice_list.html",{"invoices":invoices})

@membership_required()
@require_http_methods(["GET","POST"])
def sales_invoice_detail(request,invoice_id):
    invoice=get_object_or_404(SalesInvoice.objects.filter(organization=request.membership.organization).select_related("sales_order","sales_order__customer").prefetch_related("lines","payment_records"),pk=invoice_id)
    form=InvoicePaymentForm(request.POST or None)
    if request.method=="POST" and form.is_valid():
        try:
            record,created=record_invoice_payment(organization=request.membership.organization,actor=request.user,invoice_id=invoice.pk,
                amount=form.cleaned_data["amount"],reference=form.cleaned_data["reference"],idempotency_key=form.cleaned_data["idempotency_key"])
        except CommerceError as error: form.add_error(None,str(error))
        else:
            messages.success(request,"Manual payment record added." if created else "This payment was already recorded.")
            return redirect("sales_invoice_detail",invoice_id=invoice.pk)
    paid=invoice.payment_records.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    return render(request,"commerce/invoice_detail.html",{"invoice":invoice,"paid":paid,"balance":invoice.total_amount-paid,"payment_form":form})

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def sales_invoice_settings(request):
    org=request.membership.organization
    current,_=SalesInvoiceSettings.objects.get_or_create(organization=org)
    form=SalesInvoiceSettingsForm(request.POST or None,instance=current)
    if request.method=="POST" and form.is_valid():
        data=form.cleaned_data
        with transaction.atomic():
            locked=SalesInvoiceSettings.objects.select_for_update().get(organization=org)
            locked.currency_code=data["currency_code"]; locked.tax_rate=data["tax_rate"]
            locked.tax_mode=data["tax_mode"]; locked.invoice_prefix=data["invoice_prefix"]
            locked.save(update_fields=["currency_code","tax_rate","tax_mode","invoice_prefix","updated_at"])
        messages.success(request,"Invoice defaults saved. Existing invoice snapshots are unchanged.")
        return redirect("sales_invoice_settings")
    return render(request,"commerce/invoice_settings.html",{"form":form})

def _sales_order_document_lines(order,organization):
    lines=list(order.lines.select_related("product").prefetch_related("product__codes").order_by("pk"))
    reservations={item.product_id:item for item in StockReservation.objects.filter(
        organization=organization,sales_order=order,location=order.location).select_related("product")}
    return [{
        "product":line.product,
        "description":line.description or line.product.name,
        "ordered":line.quantity,
        "fulfilled":reservations[line.product_id].quantity_fulfilled if line.product_id in reservations else Decimal("0"),
        "to_pick":reservations[line.product_id].open_quantity if line.product_id in reservations else Decimal("0"),
    } for line in lines]

@membership_required()
@never_cache
@require_GET
def order_confirmation(request,order_id):
    org=request.membership.organization
    order=get_object_or_404(SalesOrder.objects.filter(
        organization=org,
    ).select_related("customer","location"),pk=order_id)
    if order.status==SalesOrder.Status.DRAFT:
        raise Http404
    response=render(request,"commerce/order_confirmation.html",{
        "order":order,"confirmation_lines":_sales_order_document_lines(order,org),
    })
    response["Cache-Control"]="private, no-store"
    return response

@membership_required()
@never_cache
@require_GET
def order_delivery_note(request,order_id,dispatch_id):
    org=request.membership.organization
    order=get_object_or_404(SalesOrder.objects.filter(organization=org).select_related("customer","location"),pk=order_id)
    dispatch=get_object_or_404(DispatchRequest.objects.filter(organization=org,sales_order=order),pk=dispatch_id)
    if not dispatch.lines.exists():
        raise Http404
    lines=dispatch.lines.select_related("sales_order_line__product").all()
    response=render(request,"commerce/order_delivery_note.html",{"order":order,"dispatch":dispatch,"lines":lines})
    response["Cache-Control"]="private, no-store"
    return response

@membership_required()
@never_cache
@require_GET
def order_picking_list(request,order_id):
    """Render a tenant-scoped, read-only live worksheet for warehouse picking."""
    org=request.membership.organization
    order=get_object_or_404(SalesOrder.objects.filter(
        organization=org,
    ).select_related("customer","location"),pk=order_id)
    if order.status==SalesOrder.Status.DRAFT:
        raise Http404
    response=render(request,"commerce/order_picking_list.html",{
        "order":order,"picking_lines":_sales_order_document_lines(order,org),
    })
    response["Cache-Control"]="private, no-store"
    return response

@membership_required(WRITE_ROLES)
@require_POST
def order_activate_imported(request,order_id):
    try:
        order=activate_imported_sales_order(
            organization=request.membership.organization,actor=request.user,order_id=order_id,
        )
    except (CommerceError,StockError) as error:
        messages.error(request,str(error))
    else:
        messages.success(request,"Imported draft activated and available stock reserved.")
    return redirect("order_detail",order_id=order_id)

@membership_required(STOCK_ROLES)
@require_http_methods(["GET","POST"])
def order_dispatch(request,order_id,line_id):
    org=request.membership.organization
    order=get_object_or_404(SalesOrder.objects.filter(organization=org),pk=order_id)
    line=get_object_or_404(SalesOrderLine.objects.filter(order=order),pk=line_id)
    reservation=get_object_or_404(StockReservation.objects.filter(sales_order=order,product=line.product,location=order.location))
    form=DispatchForm(request.POST or None)
    if request.method=="POST" and form.is_valid():
        d=form.cleaned_data
        try: dispatch_order(organization=org,actor=request.user,order=order,idempotency_key=d["idempotency_key"],quantities={line.pk:d["quantity"]})
        except (CommerceError,StockError) as exc: form.add_error(None,str(exc))
        else:
            dispatch=DispatchRequest.objects.filter(organization=org,idempotency_key=d["idempotency_key"],sales_order=order).first()
            if dispatch and dispatch.lines.exists():
                return redirect("order_delivery_note",order_id=order.pk,dispatch_id=dispatch.pk)
            messages.success(request,"Dispatch recorded in stock history.")
            return redirect("order_detail",order_id=order.pk)
    return render(request,"commerce/dispatch_form.html",{"form":form,"order":order,"line":line,"reservation":reservation})

@membership_required(STOCK_ROLES)
@require_http_methods(["GET","POST"])
def order_dispatch_bulk(request,order_id):
    org=request.membership.organization
    order=get_object_or_404(SalesOrder.objects.filter(organization=org),pk=order_id)
    reservations={item.product_id:item for item in StockReservation.objects.filter(sales_order=order).select_related("product")}
    order_lines=list(order.lines.select_related("product").prefetch_related("product__codes").order_by("pk"))
    lines=[]
    for line in order_lines:
        reservation=reservations.get(line.product_id)
        if reservation and reservation.open_quantity>0:
            lines.append((line.pk,f"{line.description or line.product.name} · {line.product.primary_code}",reservation.open_quantity))
    if order.status!=SalesOrder.Status.OPEN or not lines:
        messages.info(request,"This order has no remaining quantities to dispatch.")
        return redirect("order_detail",order_id=order.pk)
    scanning=request.method=="POST" and request.POST.get("action")=="scan_lookup"
    focus_field_name=""
    form=BulkLineQuantityForm(None if scanning else request.POST or None,items=lines)
    if scanning:
        raw_scan_code=request.POST.get("scan_code","")
        too_long=len(raw_scan_code)>64
        scan_code="" if too_long else "".join(raw_scan_code.split()).upper()
        product_code=ProductCode.objects.filter(organization=org,code=scan_code,
            product__organization=org,product__is_archived=False).first() if scan_code else None
        if too_long:
            messages.error(request,"Product codes must be 64 characters or fewer.")
        elif product_code is None:
            messages.error(request,"No active product has that code in this workspace.")
        else:
            line=next((item for item in order_lines if item.product_id==product_code.product_id),None)
            if line is None:
                messages.error(request,"This product is not listed on this sales order.")
            else:
                reservation=reservations.get(line.product_id)
                if reservation is None or reservation.open_quantity<=0:
                    messages.error(request,"This sales-order item is already fully dispatched.")
                else:
                    focus_field_name=f"quantity_{line.pk}"
                    form.fields[focus_field_name].widget.attrs["autofocus"]=True
                    messages.success(request,f"{line.product.name} found. Enter the quantity dispatched, then submit the dispatch.")
    elif request.method=="POST" and form.is_valid():
        data=form.cleaned_data
        try:
            dispatch_order(organization=org,actor=request.user,order=order,idempotency_key=data["idempotency_key"],quantities=data["quantities"])
        except (CommerceError,StockError) as exc:
            form.add_error(None,str(exc))
        else:
            dispatch=DispatchRequest.objects.filter(organization=org,idempotency_key=data["idempotency_key"],sales_order=order).first()
            if dispatch and dispatch.lines.exists():
                return redirect("order_delivery_note",order_id=order.pk,dispatch_id=dispatch.pk)
            messages.success(request,"Selected quantities were dispatched together and recorded in stock history.")
            return redirect("order_detail",order_id=order.pk)
    return render(request,"commerce/bulk_dispatch_form.html",{"form":form,"order":order,"action":"dispatch","focus_field_name":focus_field_name})

@membership_required(WRITE_ROLES)
@require_http_methods(["POST"])
def order_cancel(request,order_id):
    order=get_object_or_404(SalesOrder,pk=order_id,organization=request.membership.organization)
    was_imported_draft=order.status==SalesOrder.Status.DRAFT
    try: cancel_order(organization=request.membership.organization,actor=request.user,order=order)
    except CommerceError as exc: messages.error(request,str(exc))
    else: messages.success(request,"Imported draft cancelled; no reservations were released." if was_imported_draft else "Order cancelled and remaining reservations released.")
    return redirect("order_detail",order_id=order.pk)

@membership_required()
def quote_list(request):
    quotes=Quote.objects.filter(organization=request.membership.organization).select_related("customer").order_by("-created_at")
    page=Paginator(quotes,50).get_page(request.GET.get("page"))
    previous_url,next_url=_page_links(request,page)
    return render(request,"commerce/quote_list.html",{"quotes":page,"page_obj":page,"previous_url":previous_url,"next_url":next_url})

@membership_required()
@require_http_methods(["GET","POST"])
@never_cache
def enquiry_list(request):
    organization=request.membership.organization
    if request.method=="GET" and "q" in request.GET:
        # Older/bookmarked links may contain sensitive enquiry text. Drop it
        # immediately instead of reflecting or searching with URL data.
        return redirect("enquiry_list")
    parameters=request.POST if request.method=="POST" else request.GET
    status=parameters.get("status","")[:16]
    query=parameters.get("q","").strip()[:120] if request.method=="POST" else ""
    enquiries=SalesEnquiry.objects.filter(organization=organization).select_related("customer","created_by")
    if status in SalesEnquiry.Status.values:
        enquiries=enquiries.filter(status=status)
    else:
        status=""
    if query:
        enquiries=enquiries.filter(
            Q(subject__icontains=query)|Q(details__icontains=query)|Q(contact_name__icontains=query)|
            Q(contact_email__icontains=query)|Q(customer__name__icontains=query)
        )
    page=Paginator(enquiries.order_by("-created_at","-pk"),50).get_page(parameters.get("page"))
    return render(request,"commerce/enquiry_list.html",{
        "enquiries":page,"page_obj":page,
        "status_filter":status,"query":query,"status_choices":SalesEnquiry.Status.choices,
    })

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
@never_cache
def enquiry_create(request):
    organization=request.membership.organization
    form=SalesEnquiryForm(request.POST or None,organization=organization)
    if request.method=="POST" and form.is_valid():
        enquiry=form.save(commit=False)
        enquiry.organization=organization
        enquiry.created_by=request.user
        enquiry.save()
        messages.success(request,"Customer enquiry recorded. It is visible to your workspace team.")
        return redirect("enquiry_detail",enquiry_id=enquiry.pk)
    return render(request,"commerce/enquiry_form.html",{"form":form})

@membership_required()
@require_GET
@never_cache
def enquiry_detail(request,enquiry_id):
    from .enquiry_matching import assess_sales_enquiry
    enquiry=get_object_or_404(SalesEnquiry.objects.filter(organization=request.membership.organization).select_related(
        "customer","created_by","updated_by","source_quote",
    ),pk=enquiry_id)
    manage_form=SalesEnquiryManageForm(instance=enquiry,organization=request.membership.organization)
    return render(request,"commerce/enquiry_detail.html",{
        "enquiry":enquiry,"manage_form":manage_form,"can_manage":request.membership.role in WRITE_ROLES,
        "source_quote":getattr(enquiry,"source_quote",None),
        "identified_products":assess_sales_enquiry(organization=request.membership.organization,enquiry=enquiry),
    })

@membership_required(WRITE_ROLES)
@require_POST
@never_cache
def enquiry_manage(request,enquiry_id):
    from .enquiry_matching import assess_sales_enquiry
    enquiry=get_object_or_404(SalesEnquiry.objects.filter(organization=request.membership.organization),pk=enquiry_id)
    form=SalesEnquiryManageForm(request.POST,instance=enquiry,organization=request.membership.organization)
    if form.is_valid():
        try:
            enquiry=update_sales_enquiry(organization=request.membership.organization,actor=request.user,
                enquiry_id=enquiry.pk,customer=form.cleaned_data["customer"],priority=form.cleaned_data["priority"],
                status=form.cleaned_data["status"])
        except CommerceError as error:
            form.add_error(None,str(error))
        else:
            messages.success(request,"Enquiry updated.")
            return redirect("enquiry_detail",enquiry_id=enquiry.pk)
    enquiry=get_object_or_404(SalesEnquiry.objects.filter(organization=request.membership.organization).select_related(
        "customer","created_by","updated_by","source_quote",
    ),pk=enquiry_id)
    return render(request,"commerce/enquiry_detail.html",{
        "enquiry":enquiry,"manage_form":form,"can_manage":True,"source_quote":getattr(enquiry,"source_quote",None),
        "identified_products":assess_sales_enquiry(organization=request.membership.organization,enquiry=enquiry),
    },status=400)

@membership_required()
@require_GET
def quote_document(request,quote_id):
    organization=request.membership.organization
    quote=get_object_or_404(Quote.objects.filter(organization=organization).select_related("organization","customer")
        .prefetch_related("lines__product__codes"),pk=quote_id)
    lines=[]
    total=Decimal("0.00")
    for line in quote.lines.all():
        line_total=line.quantity*line.unit_price
        total+=line_total
        lines.append({"line":line,"total":line_total})
    response=render(request,"commerce/quote_document.html",{"quote":quote,"lines":lines,"total":total})
    response["Cache-Control"]="private, no-store"
    response["X-Content-Type-Options"]="nosniff"
    return response

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def quote_create(request):
    org=request.membership.organization
    enquiry_id=request.POST.get("enquiry_id") if request.method=="POST" else request.GET.get("enquiry_id")
    enquiry=None
    if enquiry_id:
        try: enquiry_id=int(enquiry_id)
        except (TypeError,ValueError,OverflowError): raise Http404
        if enquiry_id<=0: raise Http404
        enquiry=get_object_or_404(SalesEnquiry.objects.filter(organization=org).select_related("customer"),pk=enquiry_id)
        if enquiry.status in (SalesEnquiry.Status.CLOSED,SalesEnquiry.Status.QUOTED) or not enquiry.customer_id:
            messages.error(request,"Link this open enquiry to an active customer before creating its quotation.")
            return redirect("enquiry_detail",enquiry_id=enquiry.pk)
        if hasattr(enquiry,"source_quote"):
            return redirect("enquiry_detail",enquiry_id=enquiry.pk)
    initial={"customer":enquiry.customer_id} if enquiry and request.method=="GET" else None
    raw_matched_product=request.GET.get("matched_product","") if request.method=="GET" else ""
    if enquiry and initial is not None and raw_matched_product.isascii() and raw_matched_product.isdecimal() and len(raw_matched_product)<=19:
        from .enquiry_matching import assess_sales_enquiry
        matched_product_id=int(raw_matched_product)
        match=next((row for row in assess_sales_enquiry(organization=org,enquiry=enquiry)
            if row["product"].pk==matched_product_id),None)
        if match is not None:
            initial["product"]=matched_product_id
            if match["requested_quantity"] is not None and not match["quantity_ambiguous"]:
                initial["quantity"]=format(match["requested_quantity"],"f")
    form=QuoteForm(request.POST or None,organization=org,initial=initial)
    if request.method=="POST" and form.is_valid():
        d=form.cleaned_data
        try: quote=create_quote(organization=org,actor=request.user,customer=d["customer"],lines=d["lines"],expected_units=d["expected_units"],source_enquiry=enquiry)
        except CommerceError as exc: form.add_error(None,str(exc))
        else:
            messages.success(request,"Quote created from the enquiry. No stock has been reserved.") if enquiry else messages.success(request,"Quote created. No stock has been reserved.")
            return redirect("enquiry_detail",enquiry_id=enquiry.pk) if enquiry else redirect("quote_list")
    return render(request,"commerce/quote_form.html",{"form":form,"source_enquiry":enquiry})

@membership_required(WRITE_ROLES)
@require_http_methods(["POST"])
def quote_accept(request,quote_id):
    quote=get_object_or_404(Quote,pk=quote_id,organization=request.membership.organization)
    try: accept_quote(organization=request.membership.organization,actor=request.user,quote=quote)
    except CommerceError as exc: messages.error(request,str(exc))
    else: messages.success(request,"Quote accepted. Choose a location to reserve stock and create an order.")
    return redirect("quote_list")

@membership_required(WRITE_ROLES)
@require_http_methods(["POST"])
def quote_mark_sent(request,quote_id):
    quote=get_object_or_404(Quote,pk=quote_id,organization=request.membership.organization)
    try: mark_quote_sent(organization=request.membership.organization,actor=request.user,quote=quote)
    except CommerceError as exc: messages.error(request,str(exc))
    else: messages.success(request,"Quote marked as sent. Email delivery is not configured.")
    return redirect("quote_list")

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def quote_convert(request,quote_id):
    org=request.membership.organization; quote=get_object_or_404(Quote,pk=quote_id,organization=org)
    form=QuoteConvertForm(request.POST or None,organization=org)
    if request.method=="POST" and form.is_valid():
        try: order=convert_quote_to_order(organization=org,actor=request.user,quote=quote,location=form.cleaned_data["location"])
        except (CommerceError,StockError) as exc: form.add_error(None,str(exc))
        else: messages.success(request,"Quote converted to an order and stock reserved."); return redirect("order_detail",order_id=order.pk)
    return render(request,"commerce/quote_convert.html",{"form":form,"quote":quote})

@membership_required()
def purchase_order_list(request):
    orders=PurchaseOrder.objects.filter(organization=request.membership.organization).select_related("supplier","location").prefetch_related("lines__product").order_by("-created_at")
    page=Paginator(orders,50).get_page(request.GET.get("page"))
    previous_url,next_url=_page_links(request,page)
    return render(request,"commerce/purchase_order_list.html",{"orders":page,"page_obj":page,"previous_url":previous_url,"next_url":next_url})

@membership_required(WRITE_ROLES)
@require_POST
@transaction.atomic
def purchase_order_expected_delivery_update(request,order_id):
    organization=request.membership.organization
    order=get_object_or_404(PurchaseOrder.objects.select_for_update().filter(organization=organization),pk=order_id)
    if order.status!=PurchaseOrder.Status.APPROVED:
        messages.error(request,"A supplier delivery date can only be recorded for an approved purchase order that is still open.")
        return redirect("purchase_order_list")
    form=PurchaseOrderExpectedDeliveryDateForm(request.POST)
    if not form.is_valid():
        messages.error(request,"Enter a valid expected delivery date or leave it blank to clear the date.")
        return redirect("purchase_order_list")
    order.expected_delivery_date=form.cleaned_data["expected_delivery_date"]
    order.save(update_fields=("expected_delivery_date",))
    if order.expected_delivery_date:
        messages.success(request,"Supplier expected delivery date saved. TitanByte will flag it for review if the order remains open after that date.")
    else:
        messages.success(request,"Supplier expected delivery date cleared.")
    return redirect("purchase_order_list")

@membership_required()
@require_GET
def purchase_order_document(request,order_id):
    organization=request.membership.organization
    order=get_object_or_404(PurchaseOrder.objects.filter(organization=organization).select_related("organization","supplier","location","created_by")
        .prefetch_related("lines__product__codes"),pk=order_id)
    lines=list(order.lines.select_related("product").order_by("pk"))
    from .models import SupplierProductCode
    supplier_codes=dict(SupplierProductCode.objects.filter(organization=organization,supplier_id=order.supplier_id,
        product_id__in=[line.product_id for line in lines]).values_list("product_id","code"))
    for line in lines:
        line.supplier_code=supplier_codes.get(line.product_id,"")
    response=render(request,"commerce/purchase_order_document.html",{"order":order,"lines":lines})
    response["Cache-Control"]="private, no-store"
    response["X-Content-Type-Options"]="nosniff"
    return response

@membership_required(WRITE_ROLES)
@require_POST
def purchase_order_from_suggestions(request):
    from urllib.parse import urlencode
    from django.urls import reverse
    from .services import build_reorder_bundle
    try:
        token=build_reorder_bundle(request.POST.getlist("suggestion_tokens"),request.membership.organization)
    except CommerceError as exc:
        messages.error(request,str(exc))
        return redirect("reorder_list")
    return redirect(f"{reverse('purchase_order_create')}?{urlencode({'suggestion':token})}")

@membership_required(WRITE_ROLES)
@require_POST
def purchase_order_prepare_preferred_drafts(request):
    from .services import prepare_preferred_reorder_drafts
    try:
        orders, skipped = prepare_preferred_reorder_drafts(
            organization=request.membership.organization,
            actor=request.user,
        )
    except CommerceError as error:
        messages.error(request, str(error))
        return redirect("reorder_list")
    if orders:
        from .models import PurchaseOrderLine
        line_count=PurchaseOrderLine.objects.filter(order_id__in=[order.pk for order in orders]).count()
        messages.success(request,
            f"Prepared {len(orders)} draft purchase order(s) with {line_count} suggested line(s). "
            "Review and approve each draft before ordering; no supplier was contacted.")
    elif skipped["already_in_draft"]:
        messages.info(request, "Every eligible replenishment suggestion is already included in a draft purchase order.")
    elif skipped["no_active_preference"]:
        messages.info(request, "No draft was prepared because due products need an active preferred supplier.")
    else:
        messages.info(request, "There are no current replenishment suggestions to prepare.")
    if skipped["no_active_preference"]:
        messages.info(request, f"{skipped['no_active_preference']} due product(s) without an active preferred supplier were left for manual selection.")
    return redirect("reorder_list")

@membership_required(WRITE_ROLES)
@require_http_methods(["GET","POST"])
def purchase_order_create(request):
    org=request.membership.organization
    token=(request.POST.get("suggestion_token") if request.method=="POST" else request.GET.get("suggestion")) or ""
    initial={"suggestion_token":token} if token else {}
    source_id=request.POST.get("copy_from") if request.method=="POST" else request.GET.get("copy_from")
    copy_source=get_object_or_404(PurchaseOrder.objects.filter(organization=org).select_related("supplier","location"),pk=source_id) if source_id else None
    copy_warning=""
    if copy_source:
        source_lines=list(copy_source.lines.select_related("product").order_by("pk"))
        partially_received=copy_source.status==PurchaseOrder.Status.APPROVED and any(line.quantity_received>0 for line in source_lines)
        mixed_fulfillment=partially_received and any(line.quantity_received>=line.quantity for line in source_lines)
        unavailable=(len(source_lines)<1 or len(source_lines)>5 or copy_source.supplier.is_archived or
            not copy_source.location.is_active or any(line.product.is_archived for line in source_lines) or mixed_fulfillment)
        if unavailable:
            if mixed_fulfillment:
                copy_warning=(f"Purchase order #{copy_source.pk} cannot be copied automatically because it has an already fully received line alongside partially received lines. "
                    "No lines were silently omitted; start a regular purchase order and choose active records.")
            else:
                copy_warning=(f"Purchase order #{copy_source.pk} cannot be copied automatically because it has no lines, more than five lines, "
                    "or an archived supplier, location, or product. No lines were silently omitted; start a regular purchase order and choose active records.")
        else:
            has_open_commitment=copy_source.status==PurchaseOrder.Status.APPROVED and any(line.quantity_received<line.quantity for line in source_lines)
            copy_warning=(f"Prefilled from purchase order #{copy_source.pk}. Review supplier, location and quantities before creating this new draft. "
                + ("Quantities use each line's outstanding balance; check other open purchases before approving. " if partially_received else "")
                + ("The source still has quantities open; check existing supplier commitments before approving. " if has_open_commitment and not partially_received else "")
                + "This creates a regular draft only; it does not message the supplier, approve the order, or change stock.")
            if request.method=="GET":
                initial={"copy_from":copy_source.pk,"supplier":copy_source.supplier_id,"location":copy_source.location_id}
                for index,line in enumerate(source_lines,1):
                    suffix="" if index==1 else f"_{index}"
                    initial[f"product{suffix}"]=line.product_id
                    open_quantity=line.quantity-line.quantity_received
                    quantity=(open_quantity if partially_received else line.quantity)
                    initial[f"quantity{suffix}"]=format(quantity,"f")
    if token and request.method=="GET":
        from .services import load_reorder_suggestions
        try:
            snapshots=load_reorder_suggestions(token,org)
        except CommerceError as exc:
            messages.warning(request,str(exc))
        else:
            initial["location"]=snapshots[0]["location"]
            for index,snapshot in enumerate(snapshots, start=1):
                suffix="" if index==1 else f"_{index}"
                initial[f"product{suffix}"]=snapshot["product"]
                initial[f"quantity{suffix}"]=snapshot["quantity"]
            from .models import ProductSupplierPreference
            preferred=list(ProductSupplierPreference.objects.filter(product_id__in=[item["product"] for item in snapshots],product__organization=org,
                supplier__kind=Party.Kind.SUPPLIER,supplier__is_archived=False).values_list("supplier_id",flat=True).distinct())
            if len(preferred)==1:
                initial["supplier"]=preferred[0]
    form=PurchaseOrderForm(request.POST or None,organization=org,initial=initial)
    if request.method=="POST" and form.is_valid():
        d=form.cleaned_data
        try: order=create_purchase_order(organization=org,actor=request.user,supplier=d["supplier"],location=d["location"],lines=d["lines"],suggestion_token=d["suggestion_token"] or None,expected_units=d["expected_units"])
        except CommerceError as exc: form.add_error(None,str(exc))
        else: messages.success(request,"Draft purchase order created. Approve it before receiving stock."); return redirect("purchase_order_list")
    has_suppliers=Party.objects.filter(organization=org,kind=Party.Kind.SUPPLIER,is_archived=False).exists()
    return render(request,"commerce/purchase_order_form.html",{"form":form,"has_suppliers":has_suppliers,"assisted":bool(token),"copy_source":copy_source,"copy_warning":copy_warning})

@membership_required(WRITE_ROLES)
@require_http_methods(["POST"])
def purchase_order_approve(request,order_id):
    order=get_object_or_404(PurchaseOrder,pk=order_id,organization=request.membership.organization)
    try: approve_purchase_order(organization=request.membership.organization,actor=request.user,order=order)
    except (CommerceError,PurchaseOrder.DoesNotExist) as exc: messages.error(request,str(exc))
    else: messages.success(request,"Purchase order approved and can now be received.")
    return redirect("purchase_order_list")

@membership_required(STOCK_ROLES)
@require_http_methods(["GET","POST"])
def purchase_order_receive(request,order_id,line_id):
    org=request.membership.organization; order=get_object_or_404(PurchaseOrder,pk=order_id,organization=org)
    line=get_object_or_404(PurchaseOrderLine,pk=line_id,order=order); form=ReceiveForm(request.POST or None)
    if request.method=="POST" and form.is_valid():
        d=form.cleaned_data
        try: receive_purchase_order(organization=org,actor=request.user,order=order,idempotency_key=d["idempotency_key"],quantities={line.pk:d["quantity"]})
        except (CommerceError,StockError) as exc: form.add_error(None,str(exc))
        else: messages.success(request,"Goods receipt recorded in stock history."); return redirect("purchase_order_list")
    return render(request,"commerce/receive_form.html",{"form":form,"order":order,"line":line})

@membership_required(STOCK_ROLES)
@require_http_methods(["GET","POST"])
def purchase_order_receive_bulk(request,order_id):
    org=request.membership.organization
    order=get_object_or_404(PurchaseOrder.objects.filter(organization=org),pk=order_id)
    order_lines=list(order.lines.select_related("product").prefetch_related("product__codes").order_by("pk"))
    lines=[]
    for line in order_lines:
        remaining=line.quantity-line.quantity_received
        if remaining>0:
            lines.append((line.pk,f"{line.description or line.product.name} · {line.product.primary_code}",remaining))
    if order.status!=PurchaseOrder.Status.APPROVED or not lines:
        messages.info(request,"This purchase order has no remaining approved quantities to receive.")
        return redirect("purchase_order_list")
    scanning=request.method=="POST" and request.POST.get("action")=="scan_lookup"
    focus_field_name=""
    form=BulkLineQuantityForm(None if scanning else request.POST or None,items=lines)
    if scanning:
        raw_scan_code=request.POST.get("scan_code","")
        too_long=len(raw_scan_code)>64
        from .sourcing import supplier_product_for_purchase_scan
        product=None if too_long else supplier_product_for_purchase_scan(organization=org,supplier_id=order.supplier_id,code=raw_scan_code)
        if too_long:
            messages.error(request,"Product codes must be 64 characters or fewer.")
        elif product is None:
            messages.error(request,"No active product has that code in this workspace.")
        else:
            line=next((item for item in order_lines if item.product_id==product.pk),None)
            if line is None:
                messages.error(request,"This product is not listed on this purchase order.")
            elif line.quantity_received>=line.quantity:
                messages.error(request,"This purchase-order item is already fully received.")
            else:
                focus_field_name=f"quantity_{line.pk}"
                form.fields[focus_field_name].widget.attrs["autofocus"]=True
                messages.success(request,f"{line.product.name} found. Enter the quantity received, then submit the receipt.")
    elif request.method=="POST" and form.is_valid():
        data=form.cleaned_data
        try:
            receive_purchase_order(organization=org,actor=request.user,order=order,idempotency_key=data["idempotency_key"],quantities=data["quantities"])
        except (CommerceError,StockError) as exc:
            form.add_error(None,str(exc))
        else:
            messages.success(request,"Selected quantities were received together and recorded in stock history.")
            return redirect("purchase_order_list")
    return render(request,"commerce/bulk_dispatch_form.html",{"form":form,"order":order,"action":"receive","focus_field_name":focus_field_name})

@membership_required()
def operations_report(request):
    from .reporting import operational_report
    days_raw=request.GET.get("days","30")
    days=int(days_raw) if days_raw in ("7","30","90") else 30
    return render(request,"commerce/operations_report.html",operational_report(request.membership.organization,days))

@membership_required()
def operations_report_export(request):
    from django.utils.text import slugify
    from .reporting import operational_report_csv
    raw=request.GET.get("days","30")
    days=int(raw) if raw in ("7","30","90") else 30
    response=HttpResponse(operational_report_csv(request.membership.organization,days),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="{slugify(request.membership.organization.slug)}-operations-{days}d.csv"'
    response["X-Content-Type-Options"]="nosniff"
    return response

@membership_required()
def sales_return_list(request):
    from .models import SalesReturn
    rows=SalesReturn.objects.filter(organization=request.membership.organization).select_related("order__customer","created_by","reviewed_by").order_by("-created_at","-pk")
    page=Paginator(rows,50).get_page(request.GET.get("page"))
    previous_url,next_url=_page_links(request,page)
    return render(request,"commerce/sales_return_list.html",{"returns":page,"page_obj":page,"previous_url":previous_url,"next_url":next_url})

@membership_required(STOCK_ROLES)
@require_http_methods(["GET","POST"])
def sales_return_create(request):
    from .forms import SalesReturnForm
    from .services import create_sales_return
    org=request.membership.organization
    initial={"order":request.GET.get("order")} if request.GET.get("order") else None
    form=SalesReturnForm(request.POST or None,organization=org,initial=initial)
    if request.method=="POST" and form.is_valid():
        data=form.cleaned_data
        try:
            record,created=create_sales_return(organization=org,actor=request.user,order_id=data["order"].pk,order_line_id=data["order_line"].pk,quantity=data["quantity"],reason=data["reason"],idempotency_key=data["idempotency_key"])
        except CommerceError as exc:
            form.add_error(None,str(exc))
        else:
            messages.success(request,"Return recorded for inspection." if created else "This return request was already recorded.")
            return redirect("sales_return_detail",return_id=record.pk)
    return render(request,"commerce/sales_return_form.html",{"form":form})

@membership_required()
@require_http_methods(["GET","POST"])
def sales_return_detail(request,return_id):
    from .forms import SalesReturnReviewForm
    from .models import SalesReturn
    from .services import approve_sales_return, reject_sales_return
    org=request.membership.organization
    record=get_object_or_404(SalesReturn.objects.filter(organization=org).select_related("order__customer","order__location","created_by","reviewed_by").prefetch_related("lines__order_line__product","lines__stock_transaction"),pk=return_id)
    can_review=request.membership.role in ("owner","admin","manager")
    form=SalesReturnReviewForm(request.POST or None,initial={"restock_quantity":record.lines.first().quantity if record.lines.exists() else "0"})
    if request.method=="POST" and request.POST.get("action")=="approve":
        if form.is_valid():
            try: approve_sales_return(organization=org,actor=request.user,return_id=record.pk,restock_quantity=form.cleaned_data["restock_quantity"])
            except (CommerceError,StockError) as exc: form.add_error(None,str(exc))
            else: messages.success(request,"Return inspection recorded. Only accepted resellable quantities were added to stock."); return redirect("sales_return_detail",return_id=record.pk)
    elif request.method=="POST" and request.POST.get("action")=="reject":
        try: reject_sales_return(organization=org,actor=request.user,return_id=record.pk)
        except CommerceError as exc: messages.error(request,str(exc))
        else: messages.success(request,"Return rejected. No stock was changed."); return redirect("sales_return_detail",return_id=record.pk)
    return render(request,"commerce/sales_return_detail.html",{"sales_return":record,"line":record.lines.select_related("order_line__product","stock_transaction").first(),"form":form,"can_review":can_review})

@membership_required()
def supplier_return_list(request):
    from .models import SupplierReturn
    rows=SupplierReturn.objects.filter(organization=request.membership.organization).select_related(
        "purchase_order__supplier","purchase_order__location","created_by","dispatched_by",
    ).prefetch_related("lines__purchase_order_line__product").order_by("-created_at","-pk")
    page=Paginator(rows,50).get_page(request.GET.get("page"))
    previous_url,next_url=_page_links(request,page)
    return render(request,"commerce/supplier_return_list.html",{"returns":page,"page_obj":page,"previous_url":previous_url,"next_url":next_url})

@membership_required(STOCK_ROLES)
@require_http_methods(["GET","POST"])
def supplier_return_create(request):
    from .forms import SupplierReturnForm
    from .services import create_supplier_return
    org=request.membership.organization
    form=SupplierReturnForm(request.POST or None,organization=org)
    if request.method=="POST" and form.is_valid():
        data=form.cleaned_data
        try:
            record,created=create_supplier_return(
                organization=org,actor=request.user,purchase_order_line_id=data["purchase_order_line"].pk,
                quantity=data["quantity"],reason=data["reason"],idempotency_key=data["idempotency_key"],
            )
        except CommerceError as exc: form.add_error(None,str(exc))
        else:
            messages.success(request,"Supplier return is ready for manager dispatch." if created else "This supplier return request was already recorded.")
            return redirect("supplier_return_detail",return_id=record.pk)
    return render(request,"commerce/supplier_return_form.html",{"form":form})

@membership_required()
@require_http_methods(["GET","POST"])
def supplier_return_detail(request,return_id):
    from .models import SupplierReturn
    from .services import dispatch_supplier_return
    org=request.membership.organization
    record=get_object_or_404(SupplierReturn.objects.filter(organization=org).select_related(
        "purchase_order__supplier","purchase_order__location","created_by","dispatched_by",
    ).prefetch_related("lines__purchase_order_line__product","lines__stock_transaction"),pk=return_id)
    can_dispatch=request.membership.role in ("owner","admin","manager")
    if request.method=="POST" and request.POST.get("action")=="dispatch" and not can_dispatch:
        raise PermissionDenied
    if request.method=="POST" and can_dispatch and request.POST.get("action")=="dispatch":
        try: dispatch_supplier_return(organization=org,actor=request.user,return_id=record.pk)
        except (CommerceError,StockError) as exc: messages.error(request,str(exc))
        else: messages.success(request,"Supplier return dispatched. Stock was reduced and recorded in the movement ledger."); return redirect("supplier_return_detail",return_id=record.pk)
    return render(request,"commerce/supplier_return_detail.html",{"supplier_return":record,"line":record.lines.select_related("purchase_order_line__product","stock_transaction").first(),"can_dispatch":can_dispatch})
