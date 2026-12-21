from datetime import timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone
from imports.models import QuoteHistoryImportBatch


class Command(BaseCommand):
    help = "Delete quotation history preview batches older than 30 days; completed migration records are retained."

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=30)
        deleted, _ = QuoteHistoryImportBatch.objects.filter(
            status=QuoteHistoryImportBatch.Status.PREVIEW,
            created_at__lt=cutoff,
        ).delete()
        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} expired preview record(s). Completed imports were retained."))
