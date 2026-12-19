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
