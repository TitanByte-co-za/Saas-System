from django.contrib import admin
from .models import Category, Product, ProductCode, StockLocation

@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "category", "unit", "is_archived", "created_at")
    list_filter = ("organization", "is_archived", "category")
    search_fields = ("name", "codes__code")
    readonly_fields = ("created_at", "updated_at")
    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False

class ReadOnlyCatalogAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False

admin.site.register((Category, ProductCode, StockLocation), ReadOnlyCatalogAdmin)
