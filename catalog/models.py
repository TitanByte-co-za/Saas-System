from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from accounts.models import Organization

class Category(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="categories")
    name = models.CharField(max_length=100)
    code_prefix = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(Lower("name"), "organization", name="unique_category_name_per_org"), models.UniqueConstraint(fields=("organization", "code_prefix"), name="unique_category_prefix_per_org")]
    def __str__(self):
        return self.name

class Product(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="products")
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products")
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    unit = models.CharField(max_length=24, default="each")
    is_archived = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_products")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ("name",)
    @property
    def primary_code(self):
        return next((code.code for code in self.codes.all() if code.is_primary), "")
    def __str__(self):
        return f"{self.primary_code} · {self.name}"

class ProductCode(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="product_codes")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="codes")
    code = models.CharField(max_length=64)
    is_primary = models.BooleanField(default=False)
    source = models.CharField(max_length=32, default="manual")
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ("code",)
        constraints = [models.UniqueConstraint(fields=("organization", "code"), name="unique_code_per_org"), models.UniqueConstraint(fields=("product",), condition=Q(is_primary=True), name="one_primary_code_per_product"), models.CheckConstraint(condition=Q(code__regex=r"^[A-Z0-9][A-Z0-9._/-]*$"), name="stock_code_upper_valid_format")]

class CodeSequence(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="code_sequences")
    prefix = models.CharField(max_length=48)
    next_number = models.PositiveIntegerField(default=1)
    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "prefix"), name="unique_code_sequence")]

class StockLocation(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="stock_locations")
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=24)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("organization", "code"), name="unique_location_code_per_org")]
    def __str__(self):
        return f"{self.code} · {self.name}"
