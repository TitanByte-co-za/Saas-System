from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from accounts.models import Organization
from catalog.models import Product, StockLocation

class StockBalance(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="stock_balances")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="balances")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="balances")
    on_hand = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "product", "location"), name="unique_stock_balance"), models.CheckConstraint(condition=Q(on_hand__gte=0), name="stock_balance_nonnegative")]

class StockTransaction(models.Model):
    class Kind(models.TextChoices):
        RECEIVE = "receive", "Receive"
        ISSUE = "issue", "Issue"
        ADJUST = "adjust", "Adjustment"
        TRANSFER = "transfer", "Transfer"
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="stock_transactions")
    idempotency_key = models.UUIDField()
    request_fingerprint = models.CharField(max_length=64)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    reason = models.CharField(max_length=240)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stock_transactions")
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("organization", "idempotency_key"), name="unique_stock_request_per_org")]
        indexes = [models.Index(fields=("organization", "-created_at"), name="stock_tx_org_recent_idx")]

class StockMovement(models.Model):
    class Kind(models.TextChoices):
        RECEIVE = "receive", "Receive"
        ISSUE = "issue", "Issue"
        ADJUST = "adjust", "Adjustment"
        TRANSFER_IN = "transfer_in", "Transfer in"
        TRANSFER_OUT = "transfer_out", "Transfer out"
    transaction = models.ForeignKey(StockTransaction, on_delete=models.PROTECT, related_name="movements")
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="stock_movements")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="stock_movements")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="stock_movements")
    quantity_delta = models.DecimalField(max_digits=18, decimal_places=3)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ("-created_at",)
        constraints = [models.CheckConstraint(condition=~Q(quantity_delta=0), name="movement_nonzero")]
        indexes = [models.Index(fields=("organization", "-created_at"), name="stock_move_org_recent_idx")]

class StockReservation(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="stock_reservations")
    sales_order = models.ForeignKey("commerce.SalesOrder", on_delete=models.PROTECT, related_name="stock_reservations")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="stock_reservations")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="stock_reservations")
    quantity_reserved = models.DecimalField(max_digits=18, decimal_places=3)
    quantity_fulfilled = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    quantity_released = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        indexes = [models.Index(fields=("organization", "product", "location"), name="reservation_stock_lookup_idx")]
        constraints = [
            models.UniqueConstraint(fields=("sales_order", "product", "location"), name="unique_order_stock_reservation"),
            models.CheckConstraint(condition=Q(quantity_reserved__gt=0), name="reservation_quantity_positive"),
            models.CheckConstraint(condition=Q(quantity_fulfilled__gte=0), name="reservation_fulfilled_nonnegative"),
            models.CheckConstraint(condition=Q(quantity_released__gte=0), name="reservation_released_nonnegative"),
            models.CheckConstraint(condition=Q(quantity_fulfilled__lte=models.F("quantity_reserved") - models.F("quantity_released")), name="reservation_consumed_within_limit"),
        ]
    @property
    def open_quantity(self):
        return self.quantity_reserved - self.quantity_fulfilled - self.quantity_released

class ReorderRule(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="reorder_rules")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="reorder_rules")
    location = models.ForeignKey(StockLocation, on_delete=models.CASCADE, related_name="reorder_rules")
    reorder_point = models.DecimalField(max_digits=18, decimal_places=3)
    target_level = models.DecimalField(max_digits=18, decimal_places=3)
    is_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("product__name", "location__name")
        constraints = [
            models.UniqueConstraint(fields=("organization", "product", "location"), name="unique_reorder_rule_product_location"),
            models.CheckConstraint(condition=Q(reorder_point__gte=0), name="reorder_point_nonnegative"),
            models.CheckConstraint(condition=Q(target_level__gt=models.F("reorder_point")), name="reorder_target_above_point"),
        ]

    @transaction.atomic
    def save(self, *args, **kwargs):
        # Rule quantities are expressed in the product's unit. Existing rule
        # writers lock the rule before the product; keep that order here so an
        # assisted PO and a rule edit cannot form a rule/product lock cycle.
        product_ids={self.product_id} if self.product_id else set()
        if self.pk:
            existing=type(self).objects.select_for_update(of=("self",)).filter(pk=self.pk).first()
            if existing and existing.product_id:
                product_ids.add(existing.product_id)
        if product_ids:
            from catalog.services import lock_products_for_quantity_history
            lock_products_for_quantity_history(organization=self.organization,product_ids=product_ids)
        return super().save(*args, **kwargs)

class ReorderAlert(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Needs attention"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        RESOLVED = "resolved", "Recovered"

    rule = models.ForeignKey(ReorderRule, on_delete=models.PROTECT, related_name="alerts")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    first_triggered_at = models.DateTimeField(auto_now_add=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="reorder_alerts_acknowledged")
    resolved_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("status", "-updated_at")
        constraints = [models.UniqueConstraint(fields=("rule",), condition=Q(status__in=("active", "acknowledged")), name="unique_open_reorder_alert_per_rule")]

class StocktakeCycle(models.Model):
    """A coordinated count round whose locations remain independently postable."""
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="stocktake_cycles")
    name=models.CharField(max_length=120)
    created_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="stocktake_cycles_created")
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering=("-created_at","-pk")

class Stocktake(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        POSTED = "posted", "Posted"
        CANCELLED = "cancelled", "Cancelled"
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="stocktakes")
    cycle = models.ForeignKey(StocktakeCycle,on_delete=models.SET_NULL,null=True,blank=True,related_name="stocktakes")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="stocktakes")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stocktakes_created")
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        ordering = ("-created_at",)

class StocktakeLine(models.Model):
    stocktake = models.ForeignKey(Stocktake, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="stocktake_lines")
    expected_quantity = models.DecimalField(max_digits=18, decimal_places=3)
    movement_watermark = models.PositiveBigIntegerField(default=0)
    counted_quantity = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("stocktake", "product"), name="unique_stocktake_product"),
            models.CheckConstraint(condition=Q(expected_quantity__gte=0), name="stocktake_expected_nonnegative"),
            models.CheckConstraint(condition=Q(counted_quantity__isnull=True) | Q(counted_quantity__gte=0), name="stocktake_counted_nonnegative"),
        ]
