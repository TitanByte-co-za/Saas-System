from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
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

class ProductSupplierPreference(models.Model):
    """Optional tenant-safe preferred source for one catalogue product."""
    product=models.OneToOneField(Product,on_delete=models.CASCADE,related_name="supplier_preference")
    supplier=models.ForeignKey(Party,on_delete=models.PROTECT,related_name="preferred_products")
    def clean(self):
        from django.core.exceptions import ValidationError
        if self.product_id and self.supplier_id:
            product_org=Product.objects.filter(pk=self.product_id).values_list("organization_id",flat=True).first()
            supplier=Party.objects.filter(pk=self.supplier_id).values("organization_id","kind","is_archived").first()
            if not supplier or supplier["organization_id"]!=product_org or supplier["kind"]!=Party.Kind.SUPPLIER or supplier["is_archived"]:
                raise ValidationError("Choose an active supplier in the product's organization.")
    def save(self,*args,**kwargs):
        # Model save is a common write path; enforce the cross-tenant and
        # active-supplier invariant even when a caller omits full_clean().
        self.full_clean()
        return super().save(*args,**kwargs)

class SupplierProductCode(models.Model):
    """A supplier's exact item number for a tenant catalogue product."""
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="supplier_product_codes")
    supplier=models.ForeignKey(Party,on_delete=models.CASCADE,related_name="supplier_product_codes")
    product=models.ForeignKey(Product,on_delete=models.CASCADE,related_name="supplier_codes")
    code=models.CharField(max_length=64)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=("supplier__name","code","pk")
        constraints=[models.UniqueConstraint(fields=("organization","supplier","code"),name="unique_supplier_product_code")]
        indexes=[models.Index(fields=("organization","product"),name="supplier_code_product_idx")]
    def clean(self):
        from django.core.exceptions import ValidationError
        from catalog.codes import validate_code
        try:
            self.code=validate_code(self.code)
        except ValueError as error:
            raise ValidationError({"code":str(error)}) from error
        product=Product.objects.filter(pk=self.product_id).values("organization_id","is_archived").first() if self.product_id else None
        supplier=Party.objects.filter(pk=self.supplier_id).values("organization_id","kind","is_archived").first() if self.supplier_id else None
        if not product or product["organization_id"]!=self.organization_id or product["is_archived"]:
            raise ValidationError({"product":"Choose an active product in this workspace."})
        if not supplier or supplier["organization_id"]!=self.organization_id or supplier["kind"]!=Party.Kind.SUPPLIER or supplier["is_archived"]:
            raise ValidationError({"supplier":"Choose an active supplier in this workspace."})
    def save(self,*args,**kwargs):
        # Keep the tenant/supplier/product invariant for direct ORM writes too.
        self.full_clean()
        return super().save(*args,**kwargs)

class PartyImportBatch(models.Model):
    class Status(models.TextChoices):
        PREVIEW="preview","Preview"
        COMPLETED="completed","Completed"
        DISCARDED="discarded","Discarded"
        EXPIRED="expired","Expired"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="party_import_batches")
    kind=models.CharField(max_length=12,choices=Party.Kind.choices)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="party_import_batches")
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.PREVIEW)
    file_name=models.CharField(max_length=255)
    rows=models.JSONField(default=list)
    created_at=models.DateTimeField(auto_now_add=True)
    expires_at=models.DateTimeField(default=timezone.now)
    completed_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        ordering=("-created_at",)
        indexes=[models.Index(fields=("organization","status","created_at"),name="party_import_org_status_idx")]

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
    description=models.CharField(max_length=240,blank=True,default="")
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
    description=models.CharField(max_length=240,blank=True,default="")
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    quantity_received=models.DecimalField(max_digits=18,decimal_places=3,default=0)
    reorder_rule=models.ForeignKey("inventory.ReorderRule",on_delete=models.PROTECT,null=True,blank=True,related_name="assisted_purchase_lines")
    suggested_quantity=models.DecimalField(max_digits=18,decimal_places=3,null=True,blank=True)
    suggested_position=models.DecimalField(max_digits=18,decimal_places=3,null=True,blank=True)
    class Meta:
        constraints=[
            models.CheckConstraint(condition=models.Q(reorder_rule__isnull=True,suggested_quantity__isnull=True,suggested_position__isnull=True) | models.Q(reorder_rule__isnull=False,suggested_quantity__isnull=False,suggested_position__isnull=False),name="po_suggestion_snapshot_complete"),
            models.CheckConstraint(condition=models.Q(suggested_quantity__isnull=True) | models.Q(suggested_quantity__gt=0),name="po_suggestion_quantity_positive"),
        ]

class DispatchRequest(models.Model):
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="dispatch_requests")
    idempotency_key=models.UUIDField()
    fingerprint=models.CharField(max_length=64)
    sales_order=models.ForeignKey(SalesOrder,on_delete=models.PROTECT,null=True,blank=True,related_name="dispatch_requests")
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="dispatch_requests")
    customer_name_snapshot=models.CharField(max_length=180,blank=True,default="")
    location_name_snapshot=models.CharField(max_length=180,blank=True,default="")
    location_code_snapshot=models.CharField(max_length=24,blank=True,default="")
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints=[models.UniqueConstraint(fields=("organization","idempotency_key"),name="unique_dispatch_request_per_org")]

class DispatchLine(models.Model):
    """The exact item quantity recorded by one successful dispatch request."""
    dispatch_request=models.ForeignKey(DispatchRequest,on_delete=models.CASCADE,related_name="lines")
    sales_order_line=models.ForeignKey(SalesOrderLine,on_delete=models.PROTECT,related_name="dispatch_lines")
    stock_transaction=models.OneToOneField("inventory.StockTransaction",on_delete=models.PROTECT,related_name="dispatch_line")
    product_code_snapshot=models.CharField(max_length=64)
    description_snapshot=models.CharField(max_length=240)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    class Meta:
        ordering=("pk",)
        constraints=[
            models.UniqueConstraint(fields=("dispatch_request","sales_order_line"),name="unique_dispatch_line_per_order_line"),
            models.CheckConstraint(condition=Q(quantity__gt=0),name="dispatch_line_quantity_positive"),
        ]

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

class SalesReturn(models.Model):
    class Status(models.TextChoices):
        PENDING="pending","Pending inspection"
        ACCEPTED="accepted","Reviewed"
        REJECTED="rejected","Rejected"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="sales_returns")
    order=models.ForeignKey(SalesOrder,on_delete=models.PROTECT,related_name="returns")
    idempotency_key=models.UUIDField()
    request_fingerprint=models.CharField(max_length=64)
    reason=models.CharField(max_length=240)
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.PENDING)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="sales_returns_created")
    reviewed_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="sales_returns_reviewed")
    created_at=models.DateTimeField(auto_now_add=True)
    reviewed_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        ordering=("-created_at",)
        constraints=[models.UniqueConstraint(fields=("organization","idempotency_key"),name="unique_sales_return_request_per_org")]

class SalesReturnLine(models.Model):
    sales_return=models.ForeignKey(SalesReturn,on_delete=models.CASCADE,related_name="lines")
    order_line=models.ForeignKey(SalesOrderLine,on_delete=models.PROTECT,related_name="return_lines")
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    restock_quantity=models.DecimalField(max_digits=18,decimal_places=3,default=0)
    stock_transaction=models.ForeignKey("inventory.StockTransaction",on_delete=models.PROTECT,null=True,blank=True,related_name="sales_return_lines")
    class Meta:
        constraints=[
            models.UniqueConstraint(fields=("sales_return","order_line"),name="unique_sales_return_order_line"),
            models.CheckConstraint(condition=models.Q(quantity__gt=0),name="sales_return_quantity_positive"),
            models.CheckConstraint(condition=models.Q(restock_quantity__gte=0),name="sales_return_restock_nonnegative"),
            models.CheckConstraint(condition=models.Q(restock_quantity__lte=models.F("quantity")),name="sales_return_restock_within_quantity"),
        ]
