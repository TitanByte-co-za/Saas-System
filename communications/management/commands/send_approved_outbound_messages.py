from django.core.management.base import BaseCommand, CommandError

from communications.models import OutboundMessage
from communications.services import CommunicationError, dispatch_message, ensure_delivery_enabled


class Command(BaseCommand):
    help = "Submit manager-approved outbox messages once; failed or ambiguous deliveries are never retried automatically."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=25,
            help="Maximum approved messages to inspect (1–100; default 25).")

    def handle(self, *args, **options):
        limit = options["limit"]
        if not 1 <= limit <= 100:
            raise CommandError("--limit must be between 1 and 100.")
        try:
            ensure_delivery_enabled()
        except CommunicationError as error:
            raise CommandError(str(error)) from error

        rows = OutboundMessage.objects.filter(status=OutboundMessage.Status.APPROVED).select_related(
            "organization", "approved_by",
        ).order_by("approved_at", "pk")[:limit]
        submitted = failed = skipped = 0
        for message in rows:
            if message.approved_by_id is None:
                skipped += 1
                continue
            try:
                _, sent = dispatch_message(organization=message.organization,
                    actor=message.approved_by, message_id=message.pk)
            except CommunicationError:
                failed += 1
            else:
                submitted += int(sent)
                skipped += int(not sent)
        self.stdout.write(
            f"Outbox pass complete: {submitted} submitted, {failed} failed, {skipped} skipped. "
            "No failed or ambiguous message was retried."
        )
