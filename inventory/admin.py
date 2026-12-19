from django.contrib import admin
from .models import StockBalance, StockMovement, StockTransaction

@admin.register(StockBalance)
class StockBalanceAdmin(admin.ModelAdmin):
    list_display = ("organization", "product", "location", "on_hand", "updated_at")
    list_filter = ("organization", "location")
    readonly_fields = ("organization", "product", "location", "on_hand", "updated_at")
    def has_add_permission(self, request):
        return False
    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(StockTransaction)
class StockTransactionAdmin(admin.ModelAdmin):
    list_display = ("organization", "kind", "reason", "created_by", "created_at")
    list_filter = ("organization", "kind")
    readonly_fields = tuple(field.name for field in StockTransaction._meta.fields)
    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("organization", "product", "location", "kind", "quantity_delta", "created_at")
    list_filter = ("organization", "kind", "location")
    readonly_fields = tuple(field.name for field in StockMovement._meta.fields)
    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False
