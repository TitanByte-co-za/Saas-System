from decimal import Decimal, InvalidOperation
import hashlib, json, uuid
from django.db import IntegrityError, transaction
from django.db.models import Sum, F
from django.core import signing
from django.utils import timezone
from accounts.models import Membership, Organization
from accounts.services import STOCK_ROLES
from catalog.models import Product
from catalog.services import lock_products_for_quantity_history
from inventory.models import StockBalance, StockReservation, StockTransaction
from inventory.services import apply_stock_transaction, InsufficientStock, reorder_recommendations
from .models import Party, Quote, QuoteLine, SalesOrder, SalesOrderLine, PurchaseOrder, DispatchRequest, DispatchLine, PurchaseOrderLine, GoodsReceipt, GoodsReceiptLine, SalesReturn, SalesReturnLine, SupplierReturn, SupplierReturnLine, SalesEnquiry, SalesInvoiceSettings, SalesInvoice, SalesInvoiceLine, InvoicePaymentRecord

class CommerceError(Exception):
    pass

MAX_QUANTITY=Decimal("999999999999999.999")
MAX_PRICE=Decimal("9999999999999999.99")

CENT=Decimal("0.01")

def _money(value):
    return Decimal(value).quantize(CENT)

@transaction.atomic
def create_invoice_draft(*,organization,actor,order_id,currency_confirmed=False):
    """Snapshot only dispatched, not-yet-invoiced sales quantities."""
    _authorize(organization,actor)
    try: order=SalesOrder.objects.select_for_update().select_related("customer").get(pk=order_id,organization=organization)
    except SalesOrder.DoesNotExist as error: raise CommerceError("Sales order is unavailable.") from error
    dispatched={row["sales_order_line_id"]:row["quantity"] for row in DispatchLine.objects.filter(
        sales_order_line__order=order).values("sales_order_line_id").annotate(quantity=Sum("quantity"))}
    reserved={row["sales_order_line_id"]:row["quantity"] for row in SalesInvoiceLine.objects.filter(
        invoice__sales_order=order).exclude(invoice__status=SalesInvoice.Status.CANCELLED)
        .values("sales_order_line_id").annotate(quantity=Sum("quantity"))}
    candidates=[]
    for line in order.lines.select_related("product").order_by("pk"):
        quantity=dispatched.get(line.pk,Decimal("0"))-reserved.get(line.pk,Decimal("0"))
        if quantity>0: candidates.append((line,quantity))
    if not candidates: raise CommerceError("There are no dispatched quantities available to invoice.")
    settings_row,_=SalesInvoiceSettings.objects.get_or_create(organization=organization)
    settings_row=SalesInvoiceSettings.objects.select_for_update().get(pk=settings_row.pk)
    if not settings_row.currency_code:
        raise CommerceError("Set an organization currency before preparing an invoice.")
    if currency_confirmed is not True:
        raise CommerceError("Confirm that the configured currency applies to this order's saved prices.")
    if settings_row.tax_mode not in {"exclusive","inclusive"}: raise CommerceError("Invoice tax mode is invalid.")
    invoice=SalesInvoice.objects.create(organization=organization,sales_order=order,created_by=actor,
        customer_name_snapshot=order.customer.name,customer_email_snapshot=order.customer.email or "",
        currency_code=settings_row.currency_code,tax_rate=settings_row.tax_rate,tax_mode=settings_row.tax_mode,
        subtotal_amount=0,tax_amount=0,total_amount=0)
    subtotal=tax_total=total=Decimal("0.00")
    for line,quantity in candidates:
        gross=_money(quantity*line.unit_price)
        if settings_row.tax_mode=="inclusive":
            net=_money(gross/(Decimal("1")+settings_row.tax_rate/Decimal("100"))) if settings_row.tax_rate else gross
            tax=gross-net; amount=gross
        else:
            net=gross; tax=_money(net*settings_row.tax_rate/Decimal("100")); amount=net+tax
        SalesInvoiceLine.objects.create(invoice=invoice,sales_order_line=line,
            product_code_snapshot=line.product.primary_code,description_snapshot=line.description or line.product.name,
            unit_snapshot=line.product.unit,quantity=quantity,unit_price=line.unit_price,
            subtotal_amount=net,tax_amount=tax,total_amount=amount)
        subtotal+=net; tax_total+=tax; total+=amount
    invoice.subtotal_amount=subtotal; invoice.tax_amount=tax_total; invoice.total_amount=total
    invoice.save(update_fields=["subtotal_amount","tax_amount","total_amount"])
    return invoice

@transaction.atomic
def issue_sales_invoice(*,organization,actor,invoice_id):
    _authorize(organization,actor)
    invoice=SalesInvoice.objects.select_for_update().filter(pk=invoice_id,organization=organization).first()
    if invoice is None: raise CommerceError("Invoice is unavailable.")
    if invoice.status!=SalesInvoice.Status.DRAFT or not invoice.lines.exists(): raise CommerceError("Only a non-empty draft can be issued.")
    config,_=SalesInvoiceSettings.objects.get_or_create(organization=organization)
    config=SalesInvoiceSettings.objects.select_for_update().get(pk=config.pk)
    if not invoice.currency_code or len(invoice.currency_code)!=3:
        raise CommerceError("Choose a three-letter organization currency before issuing this invoice.")
    number=config.next_number
    invoice.invoice_number=f"{config.invoice_prefix}-{number:06d}"
    invoice.status=SalesInvoice.Status.ISSUED; invoice.issued_by=actor; invoice.issued_at=timezone.now()
    invoice.save(update_fields=["invoice_number","status","issued_by","issued_at"])
    config.next_number=number+1; config.save(update_fields=["next_number","updated_at"])
    return invoice

@transaction.atomic
def cancel_sales_invoice_draft(*,organization,actor,invoice_id):
    _authorize(organization,actor)
    invoice=SalesInvoice.objects.select_for_update().filter(pk=invoice_id,organization=organization).first()
    if invoice is None: raise CommerceError("Invoice is unavailable.")
    if invoice.status!=SalesInvoice.Status.DRAFT: raise CommerceError("Only a draft invoice can be cancelled.")
    invoice.status=SalesInvoice.Status.CANCELLED; invoice.cancelled_by=actor; invoice.cancelled_at=timezone.now()
    invoice.save(update_fields=["status","cancelled_by","cancelled_at"])
    return invoice

@transaction.atomic
def record_invoice_payment(*,organization,actor,invoice_id,amount,reference="",idempotency_key=None):
    _authorize(organization,actor)
    invoice=SalesInvoice.objects.select_for_update().filter(pk=invoice_id,organization=organization).first()
    if invoice is None: raise CommerceError("Invoice is unavailable.")
    if invoice.status!=SalesInvoice.Status.ISSUED: raise CommerceError("Payments can only be recorded against an issued invoice.")
    amount=_amount(amount,scale=2,maximum=MAX_PRICE)
    if amount<=0: raise CommerceError("Payment amount must be positive.")
    reference=str(reference or "").strip()[:120]
    key=idempotency_key or uuid.uuid4()
    fingerprint=hashlib.sha256(json.dumps([invoice.pk,format(amount,"f"),reference],separators=(",",":")).encode()).hexdigest()
    prior=InvoicePaymentRecord.objects.filter(organization=organization,idempotency_key=key).first()
    if prior:
        if prior.request_fingerprint!=fingerprint: raise CommerceError("Payment key was already used for a different request.")
        return prior,False
    paid=InvoicePaymentRecord.objects.filter(invoice=invoice).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    if amount>invoice.total_amount-paid: raise CommerceError("Payment exceeds the invoice balance.")
    try:
        with transaction.atomic():
            record=InvoicePaymentRecord.objects.create(organization=organization,invoice=invoice,idempotency_key=key,
                request_fingerprint=fingerprint,amount=amount,reference=reference,recorded_by=actor)
    except IntegrityError as error:
        prior=InvoicePaymentRecord.objects.filter(organization=organization,idempotency_key=key).first()
        if prior is None: raise
        if prior.request_fingerprint!=fingerprint: raise CommerceError("Payment key was already used for a different request.") from error
        return prior,False
    return record,True

def _amount(raw, *, scale, maximum):
    try: value=Decimal(raw)
    except (InvalidOperation,TypeError,ValueError): raise CommerceError("Enter a valid amount.")
    if not value.is_finite() or value.as_tuple().exponent < -scale or abs(value)>maximum:
        raise CommerceError("Amount is outside the supported precision or range.")
    return value

def _authorize(org, actor, roles=None):
    if roles is None: roles=[Membership.Role.OWNER,Membership.Role.ADMIN,Membership.Role.MANAGER]
    if not Membership.objects.filter(organization=org,user=actor,is_active=True,role__in=roles).exists():
        raise CommerceError("An active manager membership is required.")

@transaction.atomic
def create_order(*, organization, actor, customer, location, lines, source_quote=None, expected_units=None):
    _authorize(organization, actor)
    if customer.organization_id != organization.id or customer.kind != Party.Kind.CUSTOMER or customer.is_archived or location.organization_id != organization.id or not location.is_active:
        raise CommerceError("Customer or location is unavailable.")
    if source_quote and (source_quote.organization_id != organization.id or source_quote.status != Quote.Status.ACCEPTED or source_quote.customer_id != customer.pk):
        raise CommerceError("Only an accepted quote for this customer can become an order.")
    if not lines: raise CommerceError("An order needs at least one line.")
    try:
        if any(not isinstance(entry,(tuple,list)) or len(entry) not in (3,4) for entry in lines):
            raise ValueError
        product_ids=[int(entry[0]) for entry in lines]
        products=lock_products_for_quantity_history(organization=organization,product_ids=product_ids)
    except (TypeError,ValueError,IndexError,OverflowError) as error:
        raise CommerceError("Order line is invalid.") from error
    if expected_units is not None:
        for product_id in set(product_ids):
            product=products.get(product_id)
            if product is None or expected_units.get(product_id, expected_units.get(str(product_id))) != product.unit:
                raise CommerceError("This form is out of date because a product's unit changed. Refresh the form and reselect the product before submitting.")
    order=SalesOrder.objects.create(organization=organization,customer=customer,location=location,created_by=actor,source_quote=source_quote)
    seen_products=set()
    for entry in lines:
        if len(entry)==3:
            product_id,raw_quantity,raw_price=entry
            description=None
        elif len(entry)==4:
            product_id,raw_quantity,raw_price,description=entry
        else:
            raise CommerceError("Order line is invalid.")
        try: product_id=int(product_id)
        except (TypeError,ValueError,OverflowError) as error: raise CommerceError("Order line is invalid.") from error
        product=products.get(product_id)
        q,p=_amount(raw_quantity,scale=3,maximum=MAX_QUANTITY),_amount(raw_price,scale=2,maximum=MAX_PRICE)
        if not product or product_id in seen_products or q<=0 or p<0:
            raise CommerceError("Order line is invalid.")
        seen_products.add(product_id)
        balance=StockBalance.objects.select_for_update().filter(organization=organization,product=product,location=location).first()
        available=balance.on_hand if balance else Decimal("0")
        reserved=StockReservation.objects.filter(organization=organization,product=product,location=location).aggregate(n=Sum("quantity_reserved"))["n"] or Decimal("0")
        fulfilled=StockReservation.objects.filter(organization=organization,product=product,location=location).aggregate(n=Sum("quantity_fulfilled"))["n"] or Decimal("0")
        released=StockReservation.objects.filter(organization=organization,product=product,location=location).aggregate(n=Sum("quantity_released"))["n"] or Decimal("0")
        if available-reserved+fulfilled+released < q: raise InsufficientStock("Not enough available stock to reserve this order.")
        line_description=description.strip() if isinstance(description,str) and description.strip() else product.name
        SalesOrderLine.objects.create(order=order,product=product,description=line_description[:240],quantity=q,unit_price=p)
        StockReservation.objects.create(organization=organization,sales_order=order,product=product,location=location,quantity_reserved=q)
    return order

@transaction.atomic
def create_quote(*,organization,actor,customer,lines,expected_units=None,source_enquiry=None):
    _authorize(organization,actor)
    if customer.organization_id!=organization.id or customer.kind!=Party.Kind.CUSTOMER or customer.is_archived or not lines:
        raise CommerceError("A quote needs an active customer and at least one line.")
    locked_enquiry=None
    if source_enquiry is not None:
        try: enquiry_id=int(source_enquiry.pk if hasattr(source_enquiry,"pk") else source_enquiry)
        except (TypeError,ValueError,OverflowError) as error: raise CommerceError("Enquiry is unavailable.") from error
        locked_enquiry=SalesEnquiry.objects.select_for_update().filter(organization=organization,pk=enquiry_id).first()
        if (locked_enquiry is None or locked_enquiry.customer_id!=customer.pk
                or locked_enquiry.status in (SalesEnquiry.Status.CLOSED,SalesEnquiry.Status.QUOTED)
                or Quote.objects.filter(source_enquiry=locked_enquiry).exists()):
            raise CommerceError("This enquiry is unavailable for quotation. Link an active customer and verify that no quote already exists.")
    try:
        if any(not isinstance(entry,(tuple,list)) or len(entry)!=3 for entry in lines):
            raise ValueError
        products=lock_products_for_quantity_history(organization=organization,product_ids=(int(entry[0]) for entry in lines))
    except (TypeError,ValueError,IndexError,OverflowError) as error:
        raise CommerceError("Quote line is invalid.") from error
    if expected_units is not None:
        for product_id in set(int(entry[0]) for entry in lines):
            product=products.get(product_id)
            if product is None or expected_units.get(product_id, expected_units.get(str(product_id))) != product.unit:
                raise CommerceError("This form is out of date because a product's unit changed. Refresh the form and reselect the product before submitting.")
    quote=Quote.objects.create(
        organization=organization,customer=customer,created_by=actor,source_enquiry=locked_enquiry,
        customer_name_snapshot=customer.name,
        contact_name_snapshot=(locked_enquiry.contact_name.strip() if locked_enquiry and locked_enquiry.contact_name.strip() else customer.name),
        contact_email_snapshot=(locked_enquiry.contact_email.strip() if locked_enquiry and locked_enquiry.contact_email.strip() else customer.email),
        contact_phone_snapshot=(locked_enquiry.contact_phone.strip() if locked_enquiry and locked_enquiry.contact_phone.strip() else customer.phone),
    )
    seen=set()
    for product_id,raw_quantity,raw_price in lines:
        try: product_id=int(product_id)
        except (TypeError,ValueError,OverflowError) as error: raise CommerceError("Quote line is invalid.") from error
        product=products.get(product_id)
        q,p=_amount(raw_quantity,scale=3,maximum=MAX_QUANTITY),_amount(raw_price,scale=2,maximum=MAX_PRICE)
        if not product or product_id in seen or q<=0 or p<0:
            raise CommerceError("Quote line is invalid.")
        seen.add(product_id)
        QuoteLine.objects.create(quote=quote,product=product,description=product.name,quantity=q,unit_price=p)
    if locked_enquiry:
        locked_enquiry.status=SalesEnquiry.Status.QUOTED
        locked_enquiry.updated_by=actor
        locked_enquiry.save(update_fields=("status","updated_by","updated_at"))
    return quote

@transaction.atomic
def update_sales_enquiry(*,organization,actor,enquiry_id,customer,priority,status):
    _authorize(organization,actor)
    try: enquiry_id=int(enquiry_id)
    except (TypeError,ValueError,OverflowError) as error: raise CommerceError("Enquiry is unavailable.") from error
    enquiry=SalesEnquiry.objects.select_for_update().filter(organization=organization,pk=enquiry_id).first()
    if enquiry is None:
        raise CommerceError("Enquiry is unavailable.")
    if customer is not None and (
        customer.organization_id!=organization.pk or customer.kind!=Party.Kind.CUSTOMER or customer.is_archived
    ):
        raise CommerceError("Choose an active customer in this workspace.")
    if priority not in SalesEnquiry.Priority.values or status not in SalesEnquiry.Status.values:
        raise CommerceError("Enquiry status or priority is invalid.")
    linked_quote=Quote.objects.filter(organization=organization,source_enquiry=enquiry).first()
    if status==SalesEnquiry.Status.QUOTED and linked_quote is None:
        raise CommerceError("Convert this enquiry to a quote before marking it quoted.")
    if linked_quote and (status!=SalesEnquiry.Status.QUOTED or customer is None or linked_quote.customer_id!=customer.pk):
        raise CommerceError("An enquiry linked to a quote must keep that customer and quoted status.")
    enquiry.customer=customer
    enquiry.priority=priority
    enquiry.status=status
    enquiry.updated_by=actor
    enquiry.save(update_fields=("customer","priority","status","updated_by","updated_at"))
    return enquiry

@transaction.atomic
def accept_quote(*,organization,actor,quote):
    _authorize(organization,actor)
    quote=Quote.objects.select_for_update().get(pk=quote.pk,organization=organization)
    if quote.status not in (Quote.Status.DRAFT,Quote.Status.SENT): raise CommerceError("Only draft or sent quotes can be accepted.")
    quote.status=Quote.Status.ACCEPTED; quote.save(update_fields=["status"])
    return quote

@transaction.atomic
def mark_quote_sent(*,organization,actor,quote):
    _authorize(organization,actor)
    quote=Quote.objects.select_for_update().get(pk=quote.pk,organization=organization)
    if quote.status!=Quote.Status.DRAFT: raise CommerceError("Only draft quotes can be marked as sent.")
    quote.status=Quote.Status.SENT
    quote.sent_at=timezone.now()
    quote.save(update_fields=["status","sent_at"])
    return quote

@transaction.atomic
def convert_quote_to_order(*,organization,actor,quote,location):
    _authorize(organization,actor)
    quote=Quote.objects.select_for_update().get(pk=quote.pk,organization=organization)
    if quote.status!=Quote.Status.ACCEPTED: raise CommerceError("Accept the quote before converting it.")
    if hasattr(quote,"converted_order"): raise CommerceError("This quote has already become an order.")
    return create_order(organization=organization,actor=actor,customer=quote.customer,location=location,lines=[(l.product_id,l.quantity,l.unit_price,l.description) for l in quote.lines.all()],source_quote=quote)

@transaction.atomic
def activate_imported_sales_order(*, organization, actor, order_id):
    """Activate a safely imported draft after rechecking stock and tenant state."""
    _authorize(organization, actor)
    order = SalesOrder.objects.select_for_update().filter(
        organization=organization, pk=order_id,
    ).select_related("customer", "location").first()
    if order is None:
        raise CommerceError("Sales order is unavailable.")
    if order.status != SalesOrder.Status.DRAFT:
        raise CommerceError("Only an imported draft order can be activated.")
    if not hasattr(order, "imported_source"):
        raise CommerceError("Only a reviewed migrated order can use this activation path.")
    if order.customer.is_archived or not order.location.is_active:
        raise CommerceError("The customer or location is unavailable; review the order before activation.")
    lines = list(order.lines.order_by("product_id", "pk"))
    if not lines or len({line.product_id for line in lines}) != len(lines):
        raise CommerceError("The draft has no valid distinct product lines.")
    try:
        products = lock_products_for_quantity_history(
            organization=organization, product_ids=[line.product_id for line in lines],
        )
    except ValueError as error:
        raise CommerceError("A product is unavailable in this organization.") from error
    if StockReservation.objects.filter(sales_order=order).exists():
        raise CommerceError("The imported draft already has reservation records; ask an administrator to review it.")
    balances = {
        balance.product_id: balance
        for balance in StockBalance.objects.select_for_update().filter(
            organization=organization, location=order.location,
            product_id__in=products,
        ).order_by("product_id")
    }
    reservations = []
    for line in lines:
        product = products[line.product_id]
        if product.is_archived:
            raise CommerceError("An archived product cannot be activated on this order.")
        balance = balances.get(product.pk)
        on_hand = balance.on_hand if balance else Decimal("0")
        totals = StockReservation.objects.filter(
            organization=organization, product=product, location=order.location,
        ).aggregate(reserved=Sum("quantity_reserved"), fulfilled=Sum("quantity_fulfilled"),
                    released=Sum("quantity_released"))
        available = on_hand - (totals["reserved"] or Decimal("0")) \
            + (totals["fulfilled"] or Decimal("0")) + (totals["released"] or Decimal("0"))
        if line.quantity <= 0 or line.unit_price < 0 or available < line.quantity:
            raise InsufficientStock("There is not enough available stock to activate this order. The draft remains unchanged.")
        reservations.append(StockReservation(
            organization=organization, sales_order=order, product=product,
            location=order.location, quantity_reserved=line.quantity,
        ))
    # Keep these row inserts in the normal product-before-balance lock order.
    StockReservation.objects.bulk_create(reservations)
    order.status = SalesOrder.Status.OPEN
    order.save(update_fields=("status",))
    return order


@transaction.atomic
def cancel_order(*,organization,actor,order):
    _authorize(organization,actor)
    order=SalesOrder.objects.select_for_update().get(pk=order.pk,organization=organization)
    if order.status not in (SalesOrder.Status.DRAFT, SalesOrder.Status.OPEN):
        raise CommerceError("Only draft or open orders can be cancelled.")
    for r in StockReservation.objects.select_for_update().filter(sales_order=order):
        r.quantity_released+=r.open_quantity; r.save(update_fields=["quantity_released"])
    order.status=SalesOrder.Status.CANCELLED; order.save(update_fields=["status"])
    return order

@transaction.atomic
def dispatch_order(*,organization,actor,order,idempotency_key,quantities):
    _authorize(organization,actor,roles=STOCK_ROLES)
    order=SalesOrder.objects.select_for_update().get(pk=order.pk,organization=organization)
    if not quantities:
        raise CommerceError("Select at least one item to dispatch.")
    try:
        normalized={int(key):value for key,value in quantities.items()}
        if len(normalized)!=len(quantities) or any(key<=0 for key in normalized):
            raise ValueError
        payload=sorted((key,format(_amount(value,scale=3,maximum=MAX_QUANTITY),"f")) for key,value in normalized.items())
    except (TypeError,ValueError,OverflowError) as error:
        raise CommerceError("One or more dispatch lines are invalid.") from error
    fingerprint=hashlib.sha256(json.dumps([order.pk,payload],separators=(",",":")).encode()).hexdigest()
    prior=DispatchRequest.objects.filter(organization=organization,idempotency_key=idempotency_key).first()
    if prior:
        if prior.fingerprint!=fingerprint: raise CommerceError("Dispatch key was already used for a different request.")
        return []
    if order.status != SalesOrder.Status.OPEN: raise CommerceError("Only open orders can be dispatched.")
    try:
        with transaction.atomic():
            dispatch_request=DispatchRequest.objects.create(organization=organization,idempotency_key=idempotency_key,
                fingerprint=fingerprint,sales_order=order,created_by=actor,
                customer_name_snapshot=order.customer.name,location_name_snapshot=order.location.name,
                location_code_snapshot=order.location.code)
    except IntegrityError as error:
        prior=DispatchRequest.objects.filter(organization=organization,idempotency_key=idempotency_key).first()
        if prior is None:
            raise
        if prior.fingerprint!=fingerprint:
            raise CommerceError("Dispatch key was already used for a different request.") from error
        return []
    completed=[]
    lines=list(SalesOrderLine.objects.filter(order=order,pk__in=normalized).select_related("product").order_by("product_id","pk"))
    if len(lines)!=len(normalized):
        raise CommerceError("One or more dispatch lines are unavailable on this order.")
    for line in lines:
        q=_amount(normalized[line.pk],scale=3,maximum=MAX_QUANTITY)
        reservation=StockReservation.objects.select_for_update().get(sales_order=order,product=line.product,location=order.location)
        if q<=0 or q>reservation.open_quantity:
            raise CommerceError("Dispatch quantity exceeds the remaining reservation.")
        stock_key=uuid.uuid5(idempotency_key,str(line.pk))
        # Consume the reservation before the stock issue so the inventory guard
        # compares the resulting balance with other orders' open reservations.
        reservation.quantity_fulfilled+=q; reservation.save(update_fields=["quantity_fulfilled"])
        tx,_=apply_stock_transaction(organization=organization,actor=actor,product_id=line.product_id,kind=StockTransaction.Kind.ISSUE,changes=[(order.location,-q)],reason=f"Sales order {order.pk} dispatch",idempotency_key=stock_key)
        DispatchLine.objects.create(dispatch_request=dispatch_request,sales_order_line=line,
            stock_transaction=tx,product_code_snapshot=line.product.primary_code,
            description_snapshot=line.description or line.product.name,quantity=q)
        completed.append(tx)
    if all(not r.open_quantity for r in StockReservation.objects.filter(sales_order=order)):
        order.status=SalesOrder.Status.COMPLETE; order.save(update_fields=["status"])
    return completed

def _parse_reorder_item(data):
    snapshot={
        "rule":int(data["rule"]), "product":int(data["product"]), "location":int(data["location"]),
        "quantity":Decimal(data["quantity"]), "position":Decimal(data["position"]),
    }
    if any(snapshot[key]<=0 for key in ("rule","product","location")) or snapshot["quantity"]<=0 or not snapshot["quantity"].is_finite() or not snapshot["position"].is_finite():
        raise ValueError
    return snapshot

def load_reorder_suggestions(token, organization):
    try:
        data=signing.loads(token,salt="stocksystem.reorder-suggestion",max_age=3600)
        org_id=int(data["organization"])
        items=[_parse_reorder_item(item) for item in data["items"]] if "items" in data else [_parse_reorder_item(data)]
        if len(items)<1 or len(items)>5 or len({item["rule"] for item in items})!=len(items) or len({item["product"] for item in items})!=len(items):
            raise ValueError
    except (signing.BadSignature,signing.SignatureExpired,KeyError,TypeError,ValueError,InvalidOperation,OverflowError) as error:
        raise CommerceError("This replenishment link is invalid or expired. Return to Replenishment and create a fresh draft.") from error
    if org_id!=organization.pk:
        raise CommerceError("This replenishment suggestion belongs to another workspace.")
    if len({item["location"] for item in items})!=1:
        raise CommerceError("All assisted purchase lines must use one stock location.")
    return items

def load_reorder_suggestion(token, organization):
    items=load_reorder_suggestions(token,organization)
    if len(items)!=1:
        raise CommerceError("This link contains several replenishment suggestions. Create the assisted draft from all selected lines.")
    return {"organization":organization.pk,**items[0]}

def build_reorder_bundle(tokens, organization):
    if not 1<=len(tokens)<=5:
        raise CommerceError("Select between one and five replenishment suggestions.")
    items=[load_reorder_suggestion(token,organization) for token in tokens]
    if len({item["rule"] for item in items})!=len(items) or len({item["product"] for item in items})!=len(items):
        raise CommerceError("Each product can appear only once in an assisted purchase order.")
    if len({item["location"] for item in items})!=1:
        raise CommerceError("Choose suggestions for one stock location at a time.")
    live={entry["rule"].pk:entry for entry in reorder_recommendations(organization)}
    for item in items:
        current=live.get(item["rule"])
        if current is None or current["suggested_quantity"]!=item["quantity"] or current["inventory_position"]!=item["position"]:
            raise CommerceError("Stock changed after these suggestions were shown. Refresh Replenishment and try again.")
    return signing.dumps({"organization":organization.pk,"location":items[0]["location"],"items":[
        {"rule":item["rule"],"product":item["product"],"location":item["location"],"quantity":str(item["quantity"]),"position":str(item["position"])}
        for item in items
    ]},salt="stocksystem.reorder-suggestion",compress=True)

@transaction.atomic
def prepare_preferred_reorder_drafts(*, organization, actor=None, system_prepared=False):
    """Prepare review-only POs for due rules with valid preferred suppliers.

    Rules are locked in stable order and recommendations are recalculated after
    the locks. Existing draft lines are skipped so repeated or concurrent runs
    do not create another prepared draft for the same rule.
    """
    if system_prepared:
        if actor is not None:
            raise CommerceError("System-prepared drafts cannot be attributed to a human actor.")
    else:
        _authorize(organization, actor)
    from commerce.models import ProductSupplierPreference
    from inventory.models import ReorderRule

    first_pass = reorder_recommendations(organization)
    candidate_ids = sorted({item["rule"].pk for item in first_pass})
    if not candidate_ids:
        return [], {"already_in_draft": 0, "no_active_preference": 0}

    rules = list(ReorderRule.objects.select_for_update().filter(
        organization=organization, is_enabled=True, pk__in=candidate_ids,
    ).order_by("pk"))
    locked_ids = {rule.pk for rule in rules}
    current = [item for item in reorder_recommendations(organization) if item["rule"].pk in locked_ids]
    if not current:
        return [], {"already_in_draft": 0, "no_active_preference": 0}

    current_rule_ids = [item["rule"].pk for item in current]
    drafted_rule_ids = set(PurchaseOrderLine.objects.filter(
        order__organization=organization,
        order__status=PurchaseOrder.Status.DRAFT,
        reorder_rule_id__in=current_rule_ids,
    ).values_list("reorder_rule_id", flat=True).distinct())
    product_ids = [item["rule"].product_id for item in current]
    preference_snapshot = dict(ProductSupplierPreference.objects.filter(
        product_id__in=product_ids,
        product__organization=organization,
        supplier__organization=organization,
        supplier__kind=Party.Kind.SUPPLIER,
        supplier__is_archived=False,
    ).values_list("product_id", "supplier_id"))
    supplier_by_id = {
        supplier.pk: supplier for supplier in Party.objects.select_for_update().filter(
            pk__in=set(preference_snapshot.values()), organization=organization,
            kind=Party.Kind.SUPPLIER, is_archived=False,
        ).order_by("pk")
    }
    list(Product.objects.select_for_update().filter(
        organization=organization, pk__in=product_ids,
    ).order_by("pk"))
    # Match the supplier -> product -> preference order used by the preference
    # update service. Lock only preference rows (not joined supplier rows), then
    # use the locked current mapping if its supplier was locked in the snapshot.
    preferences = list(ProductSupplierPreference.objects.select_for_update(of=("self",)).filter(
        product_id__in=product_ids,
    ).order_by("product_id"))
    suppliers = {
        preference.product_id: preference.supplier_id for preference in preferences
        if preference.supplier_id in supplier_by_id
    }

    groups = {}
    already_in_draft = 0
    no_active_preference = 0
    for item in sorted(current, key=lambda suggestion: suggestion["rule"].pk):
        rule = item["rule"]
        if rule.pk in drafted_rule_ids:
            already_in_draft += 1
            continue
        supplier_id = suppliers.get(rule.product_id)
        if supplier_id is None or supplier_id not in supplier_by_id:
            no_active_preference += 1
            continue
        groups.setdefault((supplier_id, rule.location_id), []).append(item)

    prepared = []
    for (supplier_id, location_id), suggestions in sorted(groups.items()):
        for start in range(0, len(suggestions), 5):
            batch = suggestions[start:start + 5]
            token = signing.dumps({
                "organization": organization.pk,
                "location": location_id,
                "items": [{
                    "rule": item["rule"].pk,
                    "product": item["rule"].product_id,
                    "location": location_id,
                    "quantity": format(item["suggested_quantity"], "f"),
                    "position": format(item["inventory_position"], "f"),
                } for item in batch],
            }, salt="stocksystem.reorder-suggestion", compress=True)
            order = create_purchase_order(
                organization=organization,
                actor=actor,
                system_prepared=system_prepared,
                supplier=supplier_by_id[supplier_id],
                location=batch[0]["rule"].location,
                lines=[(item["rule"].product_id, item["suggested_quantity"]) for item in batch],
                suggestion_token=token,
            )
            prepared.append(order)
    return prepared, {"already_in_draft": already_in_draft, "no_active_preference": no_active_preference}

@transaction.atomic
def approve_purchase_order(*,organization,actor,order):
    _authorize(organization,actor)
    order=PurchaseOrder.objects.select_for_update().get(pk=order.pk,organization=organization,status=PurchaseOrder.Status.DRAFT)
    from inventory.models import ReorderRule, StockBalance
    lines=list(order.lines.select_for_update().order_by("product_id"))
    rule_ids=sorted({line.reorder_rule_id for line in lines if line.reorder_rule_id})
    rules={rule.pk:rule for rule in ReorderRule.objects.select_for_update().filter(organization=organization,pk__in=rule_ids).order_by("pk")}
    # Every approval path locks all affected balances. This serializes approved
    # inbound changes with other approvals, stock writes, and assisted checks.
    balances=[]
    for line in lines:
        balance,_=StockBalance.objects.get_or_create(organization=organization,product=line.product,location=order.location)
        balances.append((line.product_id,balance.pk))
    for _,balance_id in sorted(set(balances)):
        StockBalance.objects.select_for_update().get(pk=balance_id)
    if rule_ids:
        live={entry["rule"].pk:entry for entry in reorder_recommendations(organization)}
        for line in lines:
            if not line.reorder_rule_id:
                continue
            rule=rules.get(line.reorder_rule_id)
            suggestion=live.get(line.reorder_rule_id)
            if (rule is None or not rule.is_enabled or rule.product_id!=line.product_id or rule.location_id!=order.location_id
                or line.suggested_quantity is None or line.suggested_position is None or suggestion is None
                or line.quantity!=line.suggested_quantity
                or suggestion["suggested_quantity"]!=line.suggested_quantity
                or suggestion["inventory_position"]!=line.suggested_position):
                raise CommerceError("Replenishment changed since this draft was prepared. Cancel it and prepare a fresh draft from current suggestions.")
    order.status=PurchaseOrder.Status.APPROVED; order.approved_by=actor; order.save(update_fields=["status","approved_by"])
    return order

@transaction.atomic
def create_purchase_order(*,organization,actor,supplier,location,lines,suggestion_token=None,expected_units=None,system_prepared=False):
    if system_prepared:
        if actor is not None or suggestion_token is None:
            raise CommerceError("System-prepared orders must be unattributed drafts based on current replenishment suggestions.")
    else:
        _authorize(organization,actor)
    if supplier.organization_id!=organization.id or supplier.kind!=Party.Kind.SUPPLIER or supplier.is_archived or location.organization_id!=organization.id or not location.is_active or not lines:
        raise CommerceError("A purchase order needs an active supplier, location, and at least one line.")
    try:
        if any(not isinstance(entry,(tuple,list)) or len(entry)!=2 for entry in lines):
            raise ValueError
        product_ids=[int(entry[0]) for entry in lines]
    except (TypeError,ValueError,IndexError,OverflowError) as error:
        raise CommerceError("Purchase order line is invalid.") from error
    suggestions=load_reorder_suggestions(suggestion_token,organization) if suggestion_token else []
    suggestions_by_product={item["product"]:item for item in suggestions}
    if suggestions:
        from inventory.models import ReorderRule
        rules={rule.pk:rule for rule in ReorderRule.objects.select_for_update().filter(
            pk__in=[item["rule"] for item in suggestions],organization=organization,is_enabled=True,
        ).order_by("pk")}
        if len(rules)!=len(suggestions) or location.pk!=suggestions[0]["location"]:
            raise CommerceError("A product, location, or reorder rule no longer matches these suggestions.")
        for item in suggestions:
            rule=rules[item["rule"]]
            if rule.product_id!=item["product"] or rule.location_id!=item["location"]:
                raise CommerceError("A product, location, or reorder rule no longer matches these suggestions.")
        live={entry["rule"].pk:entry for entry in reorder_recommendations(organization)}
        for item in suggestions:
            current=live.get(item["rule"])
            if current is None or current["suggested_quantity"]!=item["quantity"] or current["inventory_position"]!=item["position"]:
                if len(suggestions)==1:
                    raise CommerceError("Stock changed after this suggestion was shown. Return to Replenishment and prepare a fresh draft.")
                raise CommerceError("Stock changed after these suggestions were shown. Return to Replenishment and prepare a fresh draft.")
        drafted_rule_ids=set(PurchaseOrderLine.objects.filter(
            order__organization=organization,
            order__status=PurchaseOrder.Status.DRAFT,
            reorder_rule_id__in=[item["rule"] for item in suggestions],
        ).values_list("reorder_rule_id",flat=True))
        if drafted_rule_ids:
            raise CommerceError("A selected replenishment suggestion is already in a draft purchase order. Review or cancel that draft before creating another.")
    try:
        products=lock_products_for_quantity_history(organization=organization,product_ids=product_ids)
    except ValueError as error:
        raise CommerceError("Purchase order line is invalid.") from error
    if expected_units is not None:
        for product_id in set(product_ids):
            product=products.get(product_id)
            if product is None or expected_units.get(product_id, expected_units.get(str(product_id))) != product.unit:
                raise CommerceError("This form is out of date because a product's unit changed. Refresh the form and reselect the product before submitting.")
    order=PurchaseOrder.objects.create(organization=organization,supplier=supplier,location=location,
        created_by=actor,system_prepared=system_prepared)
    seen=set()
    for product_id,raw_quantity in lines:
        try: product_id=int(product_id)
        except (TypeError,ValueError,OverflowError) as error: raise CommerceError("Purchase order line is invalid.") from error
        product=products.get(product_id); q=_amount(raw_quantity,scale=3,maximum=MAX_QUANTITY)
        if not product or product_id in seen or q<=0:
            raise CommerceError("Purchase order line is invalid.")
        seen.add(product_id)
        item=suggestions_by_product.get(product.pk)
        if item and q!=item["quantity"]:
            raise CommerceError("Assisted purchase quantity must match the signed replenishment suggestion. Create a regular draft to choose another amount.")
        PurchaseOrderLine.objects.create(
            order=order,product=product,description=product.name[:240],quantity=q,
            reorder_rule=rules[item["rule"]] if item else None,
            suggested_quantity=item["quantity"] if item else None,
            suggested_position=item["position"] if item else None,
        )
    if not set(suggestions_by_product).issubset(seen):
        raise CommerceError("Assisted draft must include every selected suggested product.")
    return order

@transaction.atomic
def receive_purchase_order(*,organization,actor,order,idempotency_key,quantities):
    _authorize(organization,actor,roles=STOCK_ROLES)
    order=PurchaseOrder.objects.select_for_update().get(pk=order.pk,organization=organization)
    try:
        normalized={int(key):value for key,value in quantities.items()}
        if len(normalized)!=len(quantities) or any(key<=0 for key in normalized):
            raise ValueError
        payload=sorted((key,format(_amount(value,scale=3,maximum=MAX_QUANTITY),"f")) for key,value in normalized.items())
    except (TypeError,ValueError,OverflowError) as error:
        raise CommerceError("One or more receipt lines are invalid.") from error
    fingerprint=hashlib.sha256(json.dumps([order.pk,payload],separators=(",",":")).encode()).hexdigest()
    previous=GoodsReceipt.objects.filter(organization=organization,idempotency_key=idempotency_key).first()
    if previous:
        if previous.fingerprint!=fingerprint: raise CommerceError("Receipt key was already used for a different request.")
        return previous,False
    if order.status!=PurchaseOrder.Status.APPROVED: raise CommerceError("Only an approved purchase order can be received.")
    if not quantities: raise CommerceError("A receipt needs at least one line.")
    receipt=GoodsReceipt.objects.create(organization=organization,purchase_order=order,idempotency_key=idempotency_key,fingerprint=fingerprint,received_by=actor)
    # Lock purchase-order line rows only. Locking joined Product rows here
    # before apply_stock_transaction takes balances can deadlock a concurrent
    # stock write that holds a balance and needs a Product FK key-share lock.
    lines=list(PurchaseOrderLine.objects.select_for_update(of=("self",)).filter(order=order,pk__in=normalized).select_related("product").order_by("product_id","pk"))
    if len(lines)!=len(normalized):
        raise CommerceError("One or more receipt lines are unavailable on this purchase order.")
    for line in lines:
        line_id=line.pk
        raw=normalized[line_id]
        q=_amount(raw,scale=3,maximum=MAX_QUANTITY)
        if q<=0 or line.quantity_received+q>line.quantity:
            raise CommerceError("Receipt quantity is invalid or exceeds the open purchase quantity.")
        stock_key=uuid.uuid5(idempotency_key,str(line.pk))
        apply_stock_transaction(organization=organization,actor=actor,product_id=line.product_id,kind=StockTransaction.Kind.RECEIVE,changes=[(order.location,q)],reason=f"Purchase order {order.pk} receipt",idempotency_key=stock_key)
        line.quantity_received+=q; line.save(update_fields=["quantity_received"])
        GoodsReceiptLine.objects.create(receipt=receipt,purchase_order_line=line,quantity=q)
    if not PurchaseOrderLine.objects.filter(order=order).exclude(quantity_received__gte=F("quantity")).exists():
        order.status=PurchaseOrder.Status.RECEIVED; order.save(update_fields=["status"])
    return receipt,True

_RETURN_NAMESPACE=uuid.UUID("deab7af8-0260-4bf2-b6fc-5e63c705694d")

@transaction.atomic
def create_sales_return(*,organization,actor,order_id,order_line_id,quantity,reason,idempotency_key):
    _authorize(organization,actor,roles=STOCK_ROLES)
    try:
        order_id=int(order_id); order_line_id=int(order_line_id)
    except (TypeError,ValueError,OverflowError) as error:
        raise CommerceError("Sales order or line is invalid.") from error
    if order_id<=0 or order_line_id<=0 or not isinstance(reason,str) or not reason.strip() or not isinstance(idempotency_key,uuid.UUID):
        raise CommerceError("A valid order, line, reason, and request key are required.")
    q=_amount(quantity,scale=3,maximum=MAX_QUANTITY)
    if q<=0: raise CommerceError("A return needs a positive quantity and a reason.")
    fingerprint=hashlib.sha256(json.dumps([int(order_id),int(order_line_id),format(q,"f"),reason.strip()],separators=(",",":")).encode()).hexdigest()
    Organization.objects.select_for_update().get(pk=organization.pk)
    previous=SalesReturn.objects.filter(organization=organization,idempotency_key=idempotency_key).first()
    if previous:
        if previous.request_fingerprint!=fingerprint: raise CommerceError("Return request key was already used for different details.")
        return previous,False
    order=SalesOrder.objects.select_for_update().filter(organization=organization,pk=order_id).first()
    if order is None: raise CommerceError("Sales order is unavailable.")
    line=SalesOrderLine.objects.filter(order=order,pk=order_line_id).select_related("product").first()
    if line is None: raise CommerceError("Return line is unavailable on this sales order.")
    reservation=StockReservation.objects.filter(sales_order=order,product=line.product,location=order.location).first()
    fulfilled=reservation.quantity_fulfilled if reservation else Decimal("0.000")
    already_requested=SalesReturnLine.objects.filter(
        order_line=line,
        # Intake is recorded only after the goods physically arrive. Even a
        # rejected inspection stays tied to the shipped allowance so the same
        # units cannot be entered as a second return without a new shipment.
        sales_return__status__in=(SalesReturn.Status.PENDING,SalesReturn.Status.ACCEPTED,SalesReturn.Status.REJECTED),
    ).aggregate(total=Sum("quantity"))["total"] or Decimal("0.000")
    if q+already_requested>fulfilled:
        raise CommerceError("Return quantity exceeds the dispatched quantity not already returned or awaiting inspection.")
    record=SalesReturn.objects.create(
        organization=organization,order=order,idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,reason=reason.strip(),created_by=actor,
    )
    SalesReturnLine.objects.create(sales_return=record,order_line=line,quantity=q)
    return record,True

@transaction.atomic
def approve_sales_return(*,organization,actor,return_id,restock_quantity):
    _authorize(organization,actor)
    record=SalesReturn.objects.select_for_update().filter(organization=organization,pk=return_id).first()
    if record is None: raise CommerceError("Return is unavailable.")
    if record.status!=SalesReturn.Status.PENDING: raise CommerceError("Only pending returns can be reviewed.")
    line=record.lines.select_for_update().select_related("order_line__product","sales_return__order__location").get()
    quantity=_amount(restock_quantity,scale=3,maximum=MAX_QUANTITY)
    if quantity<0 or quantity>line.quantity: raise CommerceError("Restock quantity must be between zero and the returned quantity.")
    if quantity:
        stock_key=uuid.uuid5(_RETURN_NAMESPACE,f"{record.pk}:{line.pk}")
        tx,_=apply_stock_transaction(
            organization=organization,actor=actor,product_id=line.order_line.product_id,
            kind=StockTransaction.Kind.RECEIVE,
            changes=[(record.order.location,quantity)],
            reason=f"Customer return #{record.pk} inspection",
            idempotency_key=stock_key,
        )
        line.stock_transaction=tx
    line.restock_quantity=quantity
    line.save(update_fields=("restock_quantity","stock_transaction"))
    record.status=SalesReturn.Status.ACCEPTED; record.reviewed_by=actor; record.reviewed_at=timezone.now()
    record.save(update_fields=("status","reviewed_by","reviewed_at"))
    return record

@transaction.atomic
def reject_sales_return(*,organization,actor,return_id):
    _authorize(organization,actor)
    record=SalesReturn.objects.select_for_update().filter(organization=organization,pk=return_id).first()
    if record is None: raise CommerceError("Return is unavailable.")
    if record.status!=SalesReturn.Status.PENDING: raise CommerceError("Only pending returns can be rejected.")
    record.status=SalesReturn.Status.REJECTED; record.reviewed_by=actor; record.reviewed_at=timezone.now()
    record.save(update_fields=("status","reviewed_by","reviewed_at"))
    return record

@transaction.atomic
def create_supplier_return(*,organization,actor,purchase_order_line_id,quantity,reason,idempotency_key):
    _authorize(organization,actor,roles=STOCK_ROLES)
    try: line_id=int(purchase_order_line_id)
    except (TypeError,ValueError,OverflowError) as error: raise CommerceError("Purchase order line is invalid.") from error
    if line_id<=0 or not isinstance(reason,str) or not reason.strip() or not isinstance(idempotency_key,uuid.UUID):
        raise CommerceError("A valid received purchase order line, reason, and request key are required.")
    q=_amount(quantity,scale=3,maximum=MAX_QUANTITY)
    if q<=0: raise CommerceError("A supplier return needs a positive quantity.")
    fingerprint=hashlib.sha256(json.dumps([line_id,format(q,"f"),reason.strip()],separators=(",",":" )).encode()).hexdigest()
    Organization.objects.select_for_update().get(pk=organization.pk)
    previous=SupplierReturn.objects.filter(organization=organization,idempotency_key=idempotency_key).first()
    if previous:
        if previous.request_fingerprint!=fingerprint: raise CommerceError("Supplier return key was already used for a different request.")
        return previous,False
    snapshot=PurchaseOrderLine.objects.filter(pk=line_id,order__organization=organization).values("order_id").first()
    if snapshot is None: raise CommerceError("Purchase order line is unavailable.")
    order=PurchaseOrder.objects.select_for_update().filter(pk=snapshot["order_id"],organization=organization).first()
    if order is None: raise CommerceError("Purchase order is unavailable.")
    line=PurchaseOrderLine.objects.select_for_update().filter(pk=line_id,order=order).first()
    if line is None or line.quantity_received<=0 or order.status not in (PurchaseOrder.Status.APPROVED,PurchaseOrder.Status.RECEIVED):
        raise CommerceError("Only quantities already received on an active purchase order can be returned.")
    requested=SupplierReturnLine.objects.filter(
        purchase_order_line=line,
        supplier_return__status__in=(SupplierReturn.Status.PENDING,SupplierReturn.Status.DISPATCHED),
    ).aggregate(total=Sum("quantity"))["total"] or Decimal("0.000")
    if q+requested>line.quantity_received:
        raise CommerceError("Supplier return quantity exceeds received stock not already requested for return.")
    record=SupplierReturn.objects.create(
        organization=organization,purchase_order=order,idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,reason=reason.strip(),created_by=actor,
    )
    SupplierReturnLine.objects.create(supplier_return=record,purchase_order_line=line,quantity=q)
    return record,True

@transaction.atomic
def dispatch_supplier_return(*,organization,actor,return_id):
    _authorize(organization,actor)
    snapshot=SupplierReturn.objects.filter(organization=organization,pk=return_id).values("purchase_order_id").first()
    if snapshot is None: raise CommerceError("Supplier return is unavailable.")
    order=PurchaseOrder.objects.select_for_update().get(pk=snapshot["purchase_order_id"],organization=organization)
    record=SupplierReturn.objects.select_for_update().filter(organization=organization,pk=return_id).first()
    if record is None: raise CommerceError("Supplier return is unavailable.")
    if record.status!=SupplierReturn.Status.PENDING: raise CommerceError("Only a return awaiting dispatch can be dispatched.")
    line=record.lines.select_for_update(of=("self",)).select_related("purchase_order_line__product").get()
    stock_key=uuid.uuid5(uuid.UUID("cc0fd3d4-b435-40d8-9e37-3cdeab23accd"),f"supplier-return:{record.pk}:{line.pk}")
    tx,_=apply_stock_transaction(
        organization=organization,actor=actor,product_id=line.purchase_order_line.product_id,
        kind=StockTransaction.Kind.ISSUE,
        changes=[(order.location,-line.quantity)],
        reason=f"Supplier return #{record.pk} dispatch",
        idempotency_key=stock_key,
    )
    line.stock_transaction=tx; line.save(update_fields=("stock_transaction",))
    record.status=SupplierReturn.Status.DISPATCHED; record.dispatched_by=actor; record.dispatched_at=timezone.now()
    record.save(update_fields=("status","dispatched_by","dispatched_at"))
    return record
