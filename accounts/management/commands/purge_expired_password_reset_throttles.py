from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import PasswordResetThrottle, SignupVerification


class Command(BaseCommand):
    help = "Remove expired password-reset throttles and verified-signup credential records."

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(hours=24)
        deleted, _ = PasswordResetThrottle.objects.filter(updated_at__lt=cutoff).delete()
        signup_deleted, _ = SignupVerification.objects.filter(expires_at__lt=timezone.now()).delete()
        self.stdout.write(f"Removed {deleted} expired password-reset throttle record(s) and {signup_deleted} expired signup verification record(s).")
