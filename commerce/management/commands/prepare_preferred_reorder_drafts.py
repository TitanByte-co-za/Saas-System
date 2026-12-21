from django.core.management.base import BaseCommand

from accounts.models import Organization
from commerce.services import prepare_preferred_reorder_drafts
from modules.services import module_is_enabled


class Command(BaseCommand):
    help = "Prepare review-only purchase-order drafts for due rules with active preferred suppliers."

    def handle(self, *args, **options):
        organizations = 0
        prepared = 0
        already_in_draft = 0
        no_active_preference = 0
        skipped_disabled = 0

        for organization in Organization.objects.order_by("pk").iterator(chunk_size=100):
            if not module_is_enabled(organization, "inventory") or not module_is_enabled(organization, "purchasing"):
                skipped_disabled += 1
                continue
            drafts, skipped = prepare_preferred_reorder_drafts(
                organization=organization, actor=None, system_prepared=True,
            )
            organizations += 1
            prepared += len(drafts)
            already_in_draft += skipped["already_in_draft"]
            no_active_preference += skipped["no_active_preference"]

        self.stdout.write(self.style.SUCCESS(
            f"Prepared {prepared} review-only purchase-order draft(s) across {organizations} workspace(s); "
            f"skipped {already_in_draft} rule(s) already in drafts and {no_active_preference} rule(s) "
            f"without an active preferred supplier; skipped {skipped_disabled} workspace(s) with modules disabled. "
            "No supplier was contacted and no stock was received."
        ))
