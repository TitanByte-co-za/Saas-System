from django.db import transaction
from django.utils import timezone

from accounts.models import Membership
from .models import ReorderAlert, ReorderRule
from .services import StockError, reorder_recommendations


@transaction.atomic
def reconcile_reorder_alerts(organization):
    """Persist one tenant-scoped in-app notice per currently due reorder rule."""
    rules = list(ReorderRule.objects.select_for_update().filter(organization=organization).order_by("pk"))
    recommendations = reorder_recommendations(organization)
    due_rule_ids = {item["rule"].pk for item in recommendations}
    open_alerts = list(ReorderAlert.objects.select_for_update().filter(
        rule__organization=organization,
        status__in=(ReorderAlert.Status.ACTIVE, ReorderAlert.Status.ACKNOWLEDGED),
    ).order_by("rule_id", "pk"))
    by_rule = {alert.rule_id: alert for alert in open_alerts}
    now = timezone.now()

    for alert in open_alerts:
        if alert.rule_id not in due_rule_ids:
            alert.status = ReorderAlert.Status.RESOLVED
            alert.resolved_at = now
            alert.save(update_fields=("status", "resolved_at", "updated_at"))

    for item in recommendations:
        rule = item["rule"]
        if rule.pk not in by_rule:
            ReorderAlert.objects.create(
                rule=rule,
                status=ReorderAlert.Status.ACTIVE,
            )
    alerts = list(ReorderAlert.objects.filter(
        rule__organization=organization,
        status__in=(ReorderAlert.Status.ACTIVE, ReorderAlert.Status.ACKNOWLEDGED),
        rule__is_enabled=True,
        rule__product__is_archived=False,
        rule__location__is_active=True,
    ).select_related("rule__product", "rule__location"))
    return alerts, recommendations


@transaction.atomic
def acknowledge_reorder_alert(*, organization, actor, alert_id):
    if not Membership.objects.filter(
        organization=organization, user=actor, is_active=True,
        role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER, Membership.Role.STAFF),
    ).exists():
        raise StockError("An active stock operator membership is required.")
    rule_id = ReorderAlert.objects.filter(rule__organization=organization, pk=alert_id).values_list("rule_id", flat=True).first()
    if rule_id is None:
        raise StockError("Reorder alert is unavailable in this organization.")
    if not ReorderRule.objects.select_for_update().filter(organization=organization, pk=rule_id).exists():
        raise StockError("Reorder alert is unavailable in this organization.")
    alert = ReorderAlert.objects.select_for_update().filter(rule__organization=organization, pk=alert_id, rule_id=rule_id).first()
    if alert is None:
        raise StockError("Reorder alert is unavailable in this organization.")
    if alert.status == ReorderAlert.Status.RESOLVED:
        raise StockError("This alert was cleared after stock recovered.")
    if alert.status != ReorderAlert.Status.ACKNOWLEDGED:
        alert.status = ReorderAlert.Status.ACKNOWLEDGED
        alert.acknowledged_at = timezone.now()
        alert.acknowledged_by = actor
        alert.save(update_fields=("status", "acknowledged_at", "acknowledged_by", "updated_at"))
    return alert
