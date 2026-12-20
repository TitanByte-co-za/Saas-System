from django.core.management.base import BaseCommand
from django.utils import timezone
from commerce.models import PartyImportBatch


class Command(BaseCommand):
    help="Clear staged contact data from expired customer and supplier import previews."

    def add_arguments(self,parser):
        parser.add_argument("--dry-run",action="store_true",help="Report how many previews would be expired without changing data.")

    def handle(self,*args,**options):
        expired=PartyImportBatch.objects.filter(status=PartyImportBatch.Status.PREVIEW,expires_at__lte=timezone.now())
        count=expired.count()
        if options["dry_run"]:
            self.stdout.write(f"{count} expired contact import preview(s) would be cleared.")
            return
        expired.update(status=PartyImportBatch.Status.EXPIRED,rows=[])
        self.stdout.write(self.style.SUCCESS(f"Cleared staged contact data from {count} expired preview(s)."))
