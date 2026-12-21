from decimal import Decimal
from decimal import Decimal
from django.conf import settings
from django.core.validators import RegexValidator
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


class SupplierOfferQuerySet(models.QuerySet):
    """Offer observations are corrected by adding a row, never editing one."""
    def update(self, **kwargs):
        raise TypeError("Supplier offer observations are append-only.")
    def delete(self):
        raise TypeError("Supplier offer observations are append-only.")
    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError("Supplier offer observations are append-only.")


class SupplierOfferObservation(models.Model):
    """Tenant-recorded supplier price evidence, not a live supplier feed."""
    class EvidenceType(models.TextChoices):
        SUPPLIER_QUOTE="supplier_quote", "Supplier quote"
        HISTORICAL="historical", "Historical purchase/reference"
        ESTIMATE="estimate", "Estimate (unconfirmed)"
    class Availability(models.TextChoices):
        AVAILABLE="available", "Supplier reported available"
        LIMITED="limited", "Supplier reported limited availability"
        BACKORDER="backorder", "Supplier reported backorder"
        UNAVAILABLE="unavailable", "Supplier reported unavailable"
        UNKNOWN="unknown", "Availability not supplied"
        UNVERIFIED="unverified", "Availability not verified"

    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="supplier_offer_observations")
    supplier=models.ForeignKey(Party,on_delete=models.PROTECT,related_name="offer_observations")
    product=models.ForeignKey(Product,on_delete=models.PROTECT,related_name="supplier_offer_observations")
    evidence_type=models.CharField(max_length=20,choices=EvidenceType.choices)
    unit_price_amount=models.DecimalField(max_digits=20,decimal_places=6)
    currency_code=models.CharField(max_length=3,validators=[RegexValidator(
        regex=r"^[A-Z]{3}$",message="Enter a three-letter uppercase currency code.")])
    quantity_threshold=models.DecimalField(max_digits=18,decimal_places=3,default=Decimal("1.000"))
    unit_snapshot=models.CharField(max_length=24)
    availability=models.CharField(max_length=16,choices=Availability.choices,default=Availability.UNKNOWN)
    provenance=models.CharField(max_length=240,help_text="Record where this information came from, for example a supplier quotation reference or a dated purchase record.")
    observed_at=models.DateTimeField(auto_now_add=True)
    valid_until=models.DateField(null=True,blank=True)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="supplier_offer_observations_created")
    objects=SupplierOfferQuerySet.as_manager()

    class Meta:
        ordering=("product__name","currency_code","quantity_threshold","supplier__name","-observed_at","-pk")
        indexes=[
            models.Index(fields=("organization","product","currency_code","quantity_threshold"),name="offer_org_product_currency_idx"),
            models.Index(fields=("organization","observed_at"),name="offer_org_observed_idx"),
        ]
        constraints=[
            models.CheckConstraint(condition=models.Q(unit_price_amount__gte=0),name="supplier_offer_amount_nonnegative"),
            models.CheckConstraint(condition=models.Q(quantity_threshold__gt=0),name="supplier_offer_quantity_positive"),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        self.currency_code=(self.currency_code or "").strip().upper()
        if self.product_id and self.supplier_id:
            product=Product.objects.filter(pk=self.product_id).values("organization_id","is_archived","unit").first()
            supplier=Party.objects.filter(pk=self.supplier_id).values("organization_id","kind","is_archived").first()
            if not product or product["organization_id"]!=self.organization_id or product["is_archived"]:
                raise ValidationError({"product":"Choose an active product in this workspace."})
            if not supplier or supplier["organization_id"]!=self.organization_id or supplier["kind"]!=Party.Kind.SUPPLIER or supplier["is_archived"]:
                raise ValidationError({"supplier":"Choose an active supplier in this workspace."})
            if self.unit_snapshot and product["unit"]!=self.unit_snapshot:
                raise ValidationError({"unit_snapshot":"The product unit changed. Refresh and record the offer again using the current unit."})
        if not self.unit_snapshot:
            raise ValidationError({"unit_snapshot":"A product unit snapshot is required."})
        if not (self.provenance or "").strip():
            raise ValidationError({"provenance":"Record the source of this price information."})
        if self.evidence_type!=self.EvidenceType.SUPPLIER_QUOTE and self.availability not in (
            self.Availability.UNKNOWN,self.Availability.UNVERIFIED,
        ):
            raise ValidationError({"availability":"Only a supplier quotation can record supplier-reported current availability; historical and estimated records must use unknown or unverified."})

    def save(self,*args,**kwargs):
        if self.pk and SupplierOfferObservation.objects.filter(pk=self.pk).exists():
            raise TypeError("Supplier offer observations are append-only; create a new observation instead.")
        self.full_clean()
        return super().save(*args,**kwargs)

    def delete(self,*args,**kwargs):
        raise TypeError("Supplier offer observations are append-only.")

    @property
    def comparison_status(self):
        if self.evidence_type==self.EvidenceType.ESTIMATE:
            return "Estimate; unconfirmed"
        if self.evidence_type==self.EvidenceType.HISTORICAL:
            return "Historical reference"
        if self.valid_until is None:
            return "Quote expiry unknown"
        from django.utils import timezone
        return "Quote expired" if self.valid_until<timezone.localdate() else "Quote within recorded expiry"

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

class SalesEnquiry(models.Model):
    class Status(models.TextChoices):
        NEW="new","New"
        IN_PROGRESS="in_progress","In progress"
        QUOTED="quoted","Quoted"
        CLOSED="closed","Closed"
    class Priority(models.TextChoices):
        NORMAL="normal","Normal"
        HIGH="high","High"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="sales_enquiries")
    customer=models.ForeignKey(Party,on_delete=models.PROTECT,null=True,blank=True,related_name="sales_enquiries")
    contact_name=models.CharField(max_length=180,blank=True)
    contact_email=models.EmailField(blank=True)
    contact_phone=models.CharField(max_length=40,blank=True)
    subject=models.CharField(max_length=180)
    details=models.TextField(max_length=5000)
    priority=models.CharField(max_length=12,choices=Priority.choices,default=Priority.NORMAL)
    status=models.CharField(max_length=16,choices=Status.choices,default=Status.NEW)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="sales_enquiries_created")
    updated_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="sales_enquiries_updated")
    created_at=models.DateTimeField(auto_now_add=True)
    updated_at=models.DateTimeField(auto_now=True)
    class Meta:
        ordering=("-created_at","-pk")
        indexes=[models.Index(fields=("organization","status","created_at"),name="sales_enquiry_queue_idx")]

    def __str__(self):
        return f"{self.subject} · Enquiry #{self.pk}"

class SalesInvoiceSettings(models.Model):
    """Tenant-configured defaults for provisional sales invoice records."""
    organization=models.OneToOneField(Organization,on_delete=models.CASCADE,related_name="sales_invoice_settings")
    currency_code=models.CharField(max_length=3,blank=True,default="")
    tax_rate=models.DecimalField(max_digits=5,decimal_places=2,default=0)
    tax_mode=models.CharField(max_length=10,choices=(("exclusive","Exclusive"),("inclusive","Inclusive")),default="exclusive")
    invoice_prefix=models.CharField(max_length=20,default="INV")
    next_number=models.PositiveBigIntegerField(default=1)
    updated_at=models.DateTimeField(auto_now=True)

    class Meta:
        constraints=[
            models.CheckConstraint(condition=Q(tax_rate__gte=0,tax_rate__lte=100),name="invoice_settings_tax_rate_range"),
            models.CheckConstraint(condition=Q(next_number__gte=1),name="invoice_settings_number_positive"),
        ]

class SalesInvoiceQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoices must be created through the invoice workflow.")

    def update(self, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoice headers must be changed through the invoice workflow.")

    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoices cannot be deleted; cancel an eligible draft instead.")


class SalesInvoice(models.Model):
    class Status(models.TextChoices):
        DRAFT="draft","Draft"
        ISSUED="issued","Issued"
        CANCELLED="cancelled","Cancelled draft"

    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="sales_invoices")
    sales_order=models.ForeignKey("commerce.SalesOrder",on_delete=models.PROTECT,related_name="invoices")
    invoice_number=models.CharField(max_length=40,null=True,blank=True)
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.DRAFT)
    customer_name_snapshot=models.CharField(max_length=180)
    customer_email_snapshot=models.EmailField(blank=True)
    currency_code=models.CharField(max_length=3)
    tax_rate=models.DecimalField(max_digits=5,decimal_places=2)
    tax_mode=models.CharField(max_length=10,choices=(("exclusive","Exclusive"),("inclusive","Inclusive")),default="exclusive")
    subtotal_amount=models.DecimalField(max_digits=36,decimal_places=2)
    tax_amount=models.DecimalField(max_digits=36,decimal_places=2)
    total_amount=models.DecimalField(max_digits=36,decimal_places=2)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="sales_invoices_created")
    issued_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="sales_invoices_issued")
    created_at=models.DateTimeField(auto_now_add=True)
    issued_at=models.DateTimeField(null=True,blank=True)
    cancelled_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="sales_invoices_cancelled")
    cancelled_at=models.DateTimeField(null=True,blank=True)

    class Meta:
        ordering=("-created_at","-pk")
        constraints=[
            models.UniqueConstraint(fields=("organization","invoice_number"),condition=Q(invoice_number__isnull=False),name="unique_sales_invoice_number_per_org"),
            models.CheckConstraint(condition=Q(tax_rate__gte=0,tax_rate__lte=100),name="sales_invoice_tax_rate_range"),
            models.CheckConstraint(condition=Q(subtotal_amount__gte=0,tax_amount__gte=0,total_amount__gte=0),name="sales_invoice_amounts_nonnegative"),
            models.CheckConstraint(
                condition=Q(status="draft",invoice_number__isnull=True,issued_at__isnull=True)
                | Q(status="cancelled",invoice_number__isnull=True,issued_at__isnull=True)
                | Q(status="issued",invoice_number__isnull=False,issued_at__isnull=False,issued_by__isnull=False),
                name="sales_invoice_issue_state_complete",
            ),
        ]
        indexes=[models.Index(fields=("organization","status","created_at"),name="sales_invoice_org_status_idx")]

    objects=SalesInvoiceQuerySet.as_manager()

    def save(self,*args,**kwargs):
        if self.pk:
            prior=type(self).objects.filter(pk=self.pk).first()
            if prior and prior.status==self.Status.ISSUED:
                from django.core.exceptions import ValidationError
                raise ValidationError("Issued invoices are immutable.")
        return super().save(*args,**kwargs)

    def delete(self,*args,**kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoices cannot be deleted; cancel an eligible draft instead.")

class SalesInvoiceLineQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoice lines must be created through the invoice workflow.")

    def update(self, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoice lines must be changed through the invoice workflow.")

    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoice lines cannot be deleted.")

class SalesInvoiceLine(models.Model):
    invoice=models.ForeignKey(SalesInvoice,on_delete=models.PROTECT,related_name="lines")
    sales_order_line=models.ForeignKey("commerce.SalesOrderLine",on_delete=models.PROTECT,related_name="invoice_lines")
    product_code_snapshot=models.CharField(max_length=64)
    description_snapshot=models.CharField(max_length=240)
    unit_snapshot=models.CharField(max_length=40)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    unit_price=models.DecimalField(max_digits=18,decimal_places=2)
    subtotal_amount=models.DecimalField(max_digits=36,decimal_places=2)
    tax_amount=models.DecimalField(max_digits=36,decimal_places=2)
    total_amount=models.DecimalField(max_digits=36,decimal_places=2)

    class Meta:
        ordering=("pk",)
        constraints=[
            models.UniqueConstraint(fields=("invoice","sales_order_line"),name="unique_sales_order_line_per_invoice"),
            models.CheckConstraint(condition=Q(quantity__gt=0),name="sales_invoice_line_quantity_positive"),
            models.CheckConstraint(condition=Q(unit_price__gte=0,subtotal_amount__gte=0,tax_amount__gte=0,total_amount__gte=0),name="sales_invoice_line_amounts_nonnegative"),
        ]

    objects=SalesInvoiceLineQuerySet.as_manager()

    def save(self,*args,**kwargs):
        from django.core.exceptions import ValidationError
        invoice=SalesInvoice.objects.filter(pk=self.invoice_id).first()
        if invoice and invoice.status!=SalesInvoice.Status.DRAFT:
            raise ValidationError("Only draft invoice lines may be changed.")
        return super().save(*args,**kwargs)

    def delete(self,*args,**kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Invoice lines cannot be deleted.")

class InvoicePaymentQuerySet(models.QuerySet):
    def update(self,**kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Payment records are append-only.")
    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError("Payment records cannot be deleted.")

class InvoicePaymentRecord(models.Model):
    """Append-only manual payment record; this never contacts a payment provider."""
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="invoice_payment_records")
    invoice=models.ForeignKey(SalesInvoice,on_delete=models.PROTECT,related_name="payment_records")
    idempotency_key=models.UUIDField()
    request_fingerprint=models.CharField(max_length=64)
    amount=models.DecimalField(max_digits=36,decimal_places=2)
    reference=models.CharField(max_length=120,blank=True)
    recorded_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="invoice_payments_recorded")
    received_at=models.DateTimeField(auto_now_add=True)
    objects=InvoicePaymentQuerySet.as_manager()

    class Meta:
        ordering=("received_at","pk")
        constraints=[
            models.UniqueConstraint(fields=("organization","idempotency_key"),name="unique_invoice_payment_key_per_org"),
            models.CheckConstraint(condition=Q(amount__gt=0),name="invoice_payment_amount_positive"),
        ]

    def save(self,*args,**kwargs):
        from django.core.exceptions import ValidationError
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Payment records are append-only.")
        return super().save(*args,**kwargs)

    def delete(self,*args,**kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Payment records cannot be deleted.")

class Quote(models.Model):
    class Status(models.TextChoices):
        DRAFT="draft","Draft"
        SENT="sent","Sent"
        ACCEPTED="accepted","Accepted"
        DECLINED="declined","Declined"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="quotes")
    customer=models.ForeignKey(Party,on_delete=models.PROTECT,related_name="quotes")
    source_enquiry=models.OneToOneField(SalesEnquiry,on_delete=models.PROTECT,null=True,blank=True,related_name="source_quote")
    customer_name_snapshot=models.CharField(max_length=180,blank=True)
    contact_name_snapshot=models.CharField(max_length=180,blank=True)
    contact_email_snapshot=models.EmailField(blank=True)
    contact_phone_snapshot=models.CharField(max_length=40,blank=True)
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.DRAFT)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    created_at=models.DateTimeField(auto_now_add=True)
    sent_at=models.DateTimeField(null=True,blank=True)

class QuoteLine(models.Model):
    quote=models.ForeignKey(Quote,on_delete=models.CASCADE,related_name="lines")
    product=models.ForeignKey(Product,on_delete=models.PROTECT)
    description=models.CharField(max_length=240)
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    unit_price=models.DecimalField(max_digits=18,decimal_places=2)

class SalesOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT="draft","Draft import"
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
    expected_delivery_date=models.DateField(null=True,blank=True)
    # Scheduled/system-prepared drafts intentionally have no human creator.
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="purchase_orders_created")
    system_prepared=models.BooleanField(default=False)
    approved_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="purchase_orders_approved")
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints=[models.CheckConstraint(
            condition=models.Q(system_prepared=False)|models.Q(created_by__isnull=True),
            name="po_system_prepared_unattributed",
        )]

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

class SupplierReturn(models.Model):
    class Status(models.TextChoices):
        PENDING="pending", "Ready to dispatch"
        DISPATCHED="dispatched", "Dispatched"
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="supplier_returns")
    purchase_order=models.ForeignKey(PurchaseOrder,on_delete=models.PROTECT,related_name="supplier_returns")
    idempotency_key=models.UUIDField()
    request_fingerprint=models.CharField(max_length=64)
    reason=models.CharField(max_length=240)
    status=models.CharField(max_length=12,choices=Status.choices,default=Status.PENDING)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="supplier_returns_created")
    dispatched_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,blank=True,related_name="supplier_returns_dispatched")
    created_at=models.DateTimeField(auto_now_add=True)
    dispatched_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        ordering=("-created_at",)
        constraints=[models.UniqueConstraint(fields=("organization","idempotency_key"),name="unique_supplier_return_request_per_org")]

class SupplierReturnLine(models.Model):
    supplier_return=models.ForeignKey(SupplierReturn,on_delete=models.CASCADE,related_name="lines")
    purchase_order_line=models.ForeignKey(PurchaseOrderLine,on_delete=models.PROTECT,related_name="supplier_return_lines")
    quantity=models.DecimalField(max_digits=18,decimal_places=3)
    stock_transaction=models.ForeignKey("inventory.StockTransaction",on_delete=models.PROTECT,null=True,blank=True,related_name="supplier_return_lines")
    class Meta:
        constraints=[
            models.UniqueConstraint(fields=("supplier_return","purchase_order_line"),name="unique_supplier_return_po_line"),
            models.CheckConstraint(condition=models.Q(quantity__gt=0),name="supplier_return_quantity_positive"),
        ]
