from decimal import Decimal, InvalidOperation
import hashlib, json, uuid
from django.db import IntegrityError, transaction
from django.db.models import Sum, F
from django.core import signing
from django.utils import timezone
from accounts.models import Membership, Organization
from accounts.services import STOCK_ROLES
from catalog.models import Product
from inventory.models import StockBalance, StockReservation, StockTransaction
from inventory.services import apply_stock_transaction, InsufficientStock, reorder_recommendations
from .models import Party, Quote, QuoteLine, SalesOrder, SalesOrderLine, PurchaseOrder, DispatchRequest, DispatchLine, PurchaseOrderLine, GoodsReceipt, GoodsReceiptLine, SalesReturn, SalesReturnLine

class CommerceError(Exception):
    pass

MAX_QUANTITY=Decimal("999999999999999.999")
MAX_PRICE=Decimal("9999999999999999.99")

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
def create_order(*, organization, actor, customer, location, lines, source_quote=None):
    _authorize(organization, actor)
    if customer.organization_id != organization.id or customer.kind != Party.Kind.CUSTOMER or customer.is_archived or location.organization_id != organization.id or not location.is_active:
        raise CommerceError("Customer or location is unavailable.")
    if source_quote and (source_quote.organization_id != organization.id or source_quote.status != Quote.Status.ACCEPTED or source_quote.customer_id != customer.pk):
        raise CommerceError("Only an accepted quote for this customer can become an order.")
    order=SalesOrder.objects.create(organization=organization,customer=customer,location=location,created_by=actor,source_quote=source_quote)
    if not lines: raise CommerceError("An order needs at least one line.")
    seen_products=set()
    for entry in lines:
        if len(entry)==3:
            product_id,raw_quantity,raw_price=entry
            description=None
        elif len(entry)==4:
            product_id,raw_quantity,raw_price,description=entry
        else:
            raise CommerceError("Order line is invalid.")
        product=Product.objects.filter(pk=product_id,organization=organization,is_archived=False).first()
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
def create_quote(*,organization,actor,customer,lines):
    _authorize(organization,actor)
    if customer.organization_id!=organization.id or customer.kind!=Party.Kind.CUSTOMER or customer.is_archived or not lines:
        raise CommerceError("A quote needs an active customer and at least one line.")
    quote=Quote.objects.create(organization=organization,customer=customer,created_by=actor)
    seen=set()
    for product_id,raw_quantity,raw_price in lines:
        product=Product.objects.filter(pk=product_id,organization=organization,is_archived=False).first()
        q,p=_amount(raw_quantity,scale=3,maximum=MAX_QUANTITY),_amount(raw_price,scale=2,maximum=MAX_PRICE)
        if not product or product_id in seen or q<=0 or p<0:
            raise CommerceError("Quote line is invalid.")
        seen.add(product_id)
        QuoteLine.objects.create(quote=quote,product=product,description=product.name,quantity=q,unit_price=p)
    return quote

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
    quote.status=Quote.Status.SENT; quote.save(update_fields=["status"])
    return quote

@transaction.atomic
def convert_quote_to_order(*,organization,actor,quote,location):
    _authorize(organization,actor)
    quote=Quote.objects.select_for_update().get(pk=quote.pk,organization=organization)
    if quote.status!=Quote.Status.ACCEPTED: raise CommerceError("Accept the quote before converting it.")
    if hasattr(quote,"converted_order"): raise CommerceError("This quote has already become an order.")
    return create_order(organization=organization,actor=actor,customer=quote.customer,location=location,lines=[(l.product_id,l.quantity,l.unit_price,l.description) for l in quote.lines.all()],source_quote=quote)

@transaction.atomic
def cancel_order(*,organization,actor,order):
    _authorize(organization,actor)
    order=SalesOrder.objects.select_for_update().get(pk=order.pk,organization=organization)
    if order.status!=SalesOrder.Status.OPEN: raise CommerceError("Only open orders can be cancelled.")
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
    payload=sorted((int(k),format(_amount(v,scale=3,maximum=MAX_QUANTITY),"f")) for k,v in quantities.items())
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
    for line_id,raw_quantity in sorted(quantities.items(),key=lambda item:int(item[0])):
        line=SalesOrderLine.objects.get(pk=line_id,order=order); q=_amount(raw_quantity,scale=3,maximum=MAX_QUANTITY)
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
def create_purchase_order(*,organization,actor,supplier,location,lines,suggestion_token=None):
    _authorize(organization,actor)
    if supplier.organization_id!=organization.id or supplier.kind!=Party.Kind.SUPPLIER or supplier.is_archived or location.organization_id!=organization.id or not location.is_active or not lines:
        raise CommerceError("A purchase order needs an active supplier, location, and at least one line.")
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
    order=PurchaseOrder.objects.create(organization=organization,supplier=supplier,location=location,created_by=actor)
    seen=set()
    for product_id,raw_quantity in lines:
        product=Product.objects.filter(pk=product_id,organization=organization,is_archived=False).first(); q=_amount(raw_quantity,scale=3,maximum=MAX_QUANTITY)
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
    payload=sorted((int(k),format(_amount(v,scale=3,maximum=MAX_QUANTITY),"f")) for k,v in quantities.items())
    fingerprint=hashlib.sha256(json.dumps([order.pk,payload],separators=(",",":")).encode()).hexdigest()
    previous=GoodsReceipt.objects.filter(organization=organization,idempotency_key=idempotency_key).first()
    if previous:
        if previous.fingerprint!=fingerprint: raise CommerceError("Receipt key was already used for a different request.")
        return previous,False
    if order.status!=PurchaseOrder.Status.APPROVED: raise CommerceError("Only an approved purchase order can be received.")
    if not quantities: raise CommerceError("A receipt needs at least one line.")
    receipt=GoodsReceipt.objects.create(organization=organization,purchase_order=order,idempotency_key=idempotency_key,fingerprint=fingerprint,received_by=actor)
    for line_id,raw in quantities.items():
        line=PurchaseOrderLine.objects.select_for_update().get(pk=line_id,order=order)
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
