from django.core.management.base import BaseCommand

from accounts.models import Organization
from inventory.alerts import reconcile_reorder_alerts
from inventory.models import ReorderAlert
from modules.services import module_is_enabled


class Command(BaseCommand):
    help = "Reconcile in-app replenishment alert episodes for every workspace."

    def handle(self, *args, **options):
        organization_count = 0
        active_count = 0
        acknowledged_count = 0
        skipped_disabled = 0
        for organization in Organization.objects.order_by("pk").iterator(chunk_size=100):
            if not module_is_enabled(organization, "inventory"):
                skipped_disabled += 1
                continue
            alerts, _ = reconcile_reorder_alerts(organization)
            organization_count += 1
            active_count += sum(alert.status == ReorderAlert.Status.ACTIVE for alert in alerts)
            acknowledged_count += sum(alert.status == ReorderAlert.Status.ACKNOWLEDGED for alert in alerts)

        self.stdout.write(self.style.SUCCESS(
            f"Reconciled replenishment alerts for {organization_count} workspace(s): "
            f"{active_count} active and {acknowledged_count} acknowledged; "
            f"skipped {skipped_disabled} workspace(s) with inventory disabled."
        ))
