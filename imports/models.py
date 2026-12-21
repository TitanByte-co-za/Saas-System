import uuid
from django.conf import settings
from django.db import models
from accounts.models import Organization

class ImportBatch(models.Model):
    class Status(models.TextChoices):
        PREVIEW = "preview", "Preview"
        COMPLETED = "completed", "Completed"
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="import_batches")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stock_imports")
    original_filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PREVIEW)
    row_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        ordering = ("-created_at",)

class ImportRow(models.Model):
    batch = models.ForeignKey(ImportBatch, on_delete=models.CASCADE, related_name="rows")
    row_number = models.PositiveIntegerField()
    data = models.JSONField(default=dict)
    errors = models.JSONField(default=list)
    class Meta:
        ordering = ("row_number",)
        constraints = [models.UniqueConstraint(fields=("batch", "row_number"), name="unique_import_row_number")]

class PurchaseOrderImportBatch(models.Model):
    class Status(models.TextChoices):
        PREVIEW = "preview", "Preview"
        COMPLETED = "completed", "Completed"
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="purchase_order_import_batches")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchase_order_import_batches_created")
    original_filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PREVIEW)
    documents = models.JSONField(default=list)
    errors = models.JSONField(default=list)
    excluded_documents = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        ordering = ("-created_at",)

class ImportedPurchaseOrderSource(models.Model):
    """Tenant-local source identity for a migrated draft purchase order."""
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="imported_purchase_order_sources")
    source_record_id = models.CharField(max_length=128)
    batch = models.ForeignKey(PurchaseOrderImportBatch, on_delete=models.PROTECT, related_name="source_documents")
    purchase_order = models.OneToOneField("commerce.PurchaseOrder", on_delete=models.PROTECT, related_name="imported_source")
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ("created_at", "pk")
        constraints = [models.UniqueConstraint(fields=("organization", "source_record_id"), name="unique_imported_po_source_per_org")]


class QuoteHistoryImportBatch(models.Model):
    class Status(models.TextChoices):
        PREVIEW = "preview", "Preview"
        COMPLETED = "completed", "Completed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="quote_history_import_batches")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="quote_history_import_batches_created")
    source_workspace_key = models.CharField(max_length=128)
    original_filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PREVIEW)
    documents = models.JSONField(default=list)
    errors = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class ImportedQuoteSource(models.Model):
    """Stable source identity for an imported tenant-local quote snapshot."""

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="imported_quote_sources")
    source_workspace_key = models.CharField(max_length=128)
    source_record_id = models.CharField(max_length=128)
    source_created_at = models.DateTimeField(null=True, blank=True)
    source_enquiry_id_snapshot = models.CharField(max_length=128, blank=True, default="")
    batch = models.ForeignKey(QuoteHistoryImportBatch, on_delete=models.PROTECT, related_name="source_quotes")
    quote = models.OneToOneField("commerce.Quote", on_delete=models.PROTECT, related_name="imported_source")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [models.UniqueConstraint(
            fields=("organization", "source_workspace_key", "source_record_id"),
            name="unique_imported_quote_source_per_org",
        )]


class SalesOrderImportBatch(models.Model):
    class Status(models.TextChoices):
        PREVIEW = "preview", "Preview"
        COMPLETED = "completed", "Completed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="sales_order_import_batches")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sales_order_import_batches_created")
    source_workspace_key = models.CharField(max_length=128)
    original_filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PREVIEW)
    documents = models.JSONField(default=list)
    errors = models.JSONField(default=list)
    excluded_documents = models.PositiveIntegerField(default=0)
    excluded_reasons = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class ImportedSalesOrderSource(models.Model):
    """Tenant-local identity for an imported unfulfilled sales-order draft."""

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="imported_sales_order_sources")
    source_workspace_key = models.CharField(max_length=128)
    source_record_id = models.CharField(max_length=128)
    source_created_at = models.DateTimeField()
    batch = models.ForeignKey(SalesOrderImportBatch, on_delete=models.PROTECT, related_name="source_documents")
    sales_order = models.OneToOneField(
        "commerce.SalesOrder", on_delete=models.PROTECT, related_name="imported_source",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [models.UniqueConstraint(
            fields=("organization", "source_workspace_key", "source_record_id"),
            name="unique_imported_sales_order_source_per_org",
        )]
