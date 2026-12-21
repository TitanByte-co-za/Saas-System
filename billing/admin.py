from django.contrib import admin

from .models import BillingPlan, OrganizationSubscription, SubscriptionEvent


@admin.register(BillingPlan)
class BillingPlanAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active", "trial_days", "period_days", "grace_days", "price_minor_units", "currency_code")
    list_filter = ("is_active",)
    search_fields = ("code", "name")
    readonly_fields = ("created_at", "updated_at")
    fieldsets = (
        (None, {"fields": ("code", "name", "description", "is_active")}),
        ("Access and configurable timing", {"fields": ("module_codes", "feature_limits", "trial_days", "period_days", "grace_days"),
            "description": "The `products` and `members` limit keys are enforced for workspaces in trial, active, or grace state. Missing keys and other keys have no quota effect."}),
        ("Optional display metadata", {"fields": ("price_minor_units", "currency_code"), "description": "No price or currency is required or supplied by this application. These fields do not process payment."}),
        ("Audit", {"fields": ("created_at", "updated_at")}),
    )

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(OrganizationSubscription)
class OrganizationSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("organization", "plan", "status", "current_period_ends_at", "grace_ends_at", "cancel_at_period_end")
    list_filter = ("status", "plan")
    search_fields = ("organization__name", "plan__code")
    readonly_fields = tuple(field.name for field in OrganizationSubscription._meta.fields)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SubscriptionEvent)
class SubscriptionEventAdmin(admin.ModelAdmin):
    list_display = ("organization", "subscription", "event_type", "source", "from_status", "to_status", "occurred_at", "actor")
    list_filter = ("event_type", "source", "to_status")
    search_fields = ("organization__name", "idempotency_key")
    readonly_fields = tuple(field.name for field in SubscriptionEvent._meta.fields)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
