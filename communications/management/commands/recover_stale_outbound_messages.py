from django.core.management.base import BaseCommand

from communications.services import recover_stale_sending


class Command(BaseCommand):
    help = "Mark stale in-flight email attempts as delivery-unknown for human review; does not resend."

    def handle(self, *args, **options):
        count = recover_stale_sending()
        self.stdout.write(f"Marked {count} stale outbox message(s) delivery-unknown for review.")
