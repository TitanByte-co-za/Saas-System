from django.conf import settings
from django.db import models
from django.db.models.functions import Lower
from accounts.models import Organization
from catalog.models import Product, StockLocation

class Party(models.Model):
    class Kind(models.TextChoices):
        CUSTOMER="customer", "Customer"
        SUPPLIER="supplier", "Supplier"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="parties")
    kind=models.CharField(max_length=12,choices=Kind.choices)
    name=models.CharField(max_length=180)
    email=models.EmailField(blank=True)
    phone=models.CharField(max_length=40,blank=True)
    is_archived=models.BooleanField(default=False)
    class Meta:
        ordering=("name",)
        constraints=[models.UniqueConstraint(Lower("name"),"organization","kind",name="unique_party_name_per_kind_org")]

class Quote(models.Model):
    class Status(models.TextChoices):
        DRAFT="draft","Draft"
        SENT="sent","Sent"
        ACCEPTED="accepted","Accepted"
        DECLINED="declined","Declined"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="quotes")
    customer=models.ForeignKey(Party,on_delete=models.PROTECT,related_name="quotes")
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.DRAFT)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)

class QuoteLine(models.Model):
    quote=models.ForeignKey(Quote,on_delete=models.CASCADE,related_name="lines")
    product=models.ForeignKey(Product,on_delete=models.PROTECT)
    description=models.CharField(max_length=240)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    unit_price=models.DecimalField(max_digits=18,decimal_places=2)

class SalesOrder(models.Model):
    class Status(models.TextChoices):
        OPEN="open","Open"
        COMPLETE="complete","Complete"
        CANCELLED="cancelled","Cancelled"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="sales_orders")
    customer=models.ForeignKey(Party,on_delete=models.PROTECT,related_name="sales_orders")
    source_quote=models.OneToOneField("commerce.Quote",on_delete=models.PROTECT,null=True,blank=True,related_name="converted_order")
    location=models.ForeignKey(StockLocation,on_delete=models.PROTECT)
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.OPEN)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)

class SalesOrderLine(models.Model):
    order=models.ForeignKey(SalesOrder,on_delete=models.CASCADE,related_name="lines")
    product=models.ForeignKey(Product,on_delete=models.PROTECT)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    unit_price=models.DecimalField(max_digits=18,decimal_places=2)

class PurchaseOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT="draft","Draft"
        APPROVED="approved","Approved"
        RECEIVED="received","Received"
        CANCELLED="cancelled","Cancelled"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="purchase_orders")
    supplier=models.ForeignKey(Party,on_delete=models.PROTECT,related_name="purchase_orders")
    location=models.ForeignKey(StockLocation,on_delete=models.PROTECT)
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.DRAFT)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="purchase_orders_created")
    approved_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="purchase_orders_approved")
    created_at=models.DateTimeField(auto_now_add=True)

class PurchaseOrderLine(models.Model):
    order=models.ForeignKey(PurchaseOrder,on_delete=models.CASCADE,related_name="lines")
    product=models.ForeignKey(Product,on_delete=models.PROTECT)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    quantity_received=models.DecimalField(max_digits=18,decimal_places=3,default=0)

class DispatchRequest(models.Model):
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="dispatch_requests")
    idempotency_key=models.UUIDField()
    fingerprint=models.CharField(max_length=64)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=("organization","idempotency_key"),name="unique_dispatch_request_per_org")]

class GoodsReceipt(models.Model):
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="goods_receipts")
    purchase_order=models.ForeignKey(PurchaseOrder,on_delete=models.PROTECT,related_name="receipts")
    idempotency_key=models.UUIDField()
    fingerprint=models.CharField(max_length=64)
    received_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=("organization","idempotency_key"),name="unique_receipt_key_per_org")]

class GoodsReceiptLine(models.Model):
    receipt=models.ForeignKey(GoodsReceipt,on_delete=models.CASCADE,related_name="lines")
    purchase_order_line=models.ForeignKey(PurchaseOrderLine,on_delete=models.PROTECT)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
