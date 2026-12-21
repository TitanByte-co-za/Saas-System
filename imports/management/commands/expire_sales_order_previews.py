from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from imports.models import SalesOrderImportBatch


class Command(BaseCommand):
    help = "Delete sales-order draft migration previews older than 30 days; completed order identities are retained."

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=30)
        deleted, _ = SalesOrderImportBatch.objects.filter(
            status=SalesOrderImportBatch.Status.PREVIEW,
            created_at__lt=cutoff,
        ).delete()
        self.stdout.write(self.style.SUCCESS(
            f"Deleted {deleted} expired preview record(s). Completed imports and source identities were retained."
        ))
