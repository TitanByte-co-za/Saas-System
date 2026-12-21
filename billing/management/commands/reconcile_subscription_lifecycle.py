from django.core.management.base import BaseCommand

from billing.services import reconcile_subscription_lifecycle


class Command(BaseCommand):
    help = "Apply due subscription expiry, cancellation, and grace-period transitions without charging anyone."

    def handle(self, *args, **options):
        changed = reconcile_subscription_lifecycle()
        self.stdout.write(self.style.SUCCESS(
            f"Applied {changed} idempotent subscription lifecycle transition(s). No payment was processed."
        ))
