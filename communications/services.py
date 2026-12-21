import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from accounts.models import Membership, Organization
from accounts.services import WRITE_ROLES
from .models import DeliveryAttempt, OutboundMessage

logger = logging.getLogger("communications.delivery")


class CommunicationError(ValueError):
    pass


def _authorize(organization, actor):
    if not Membership.objects.filter(organization=organization, user=actor, is_active=True, role__in=WRITE_ROLES).exists():
        raise CommunicationError("An active manager membership is required.")


def ensure_delivery_enabled():
    if not getattr(settings, "OUTBOUND_EMAIL_ENABLED", False):
        raise CommunicationError("Outbound email is disabled by configuration.")
    backend = settings.EMAIL_BACKEND
    sender = settings.DEFAULT_FROM_EMAIL
    blocked = {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.locmem.EmailBackend",
        "django.core.mail.backends.dummy.EmailBackend",
    }
    if not sender or backend in blocked:
        if settings.DEBUG and backend == "django.core.mail.backends.locmem.EmailBackend" and sender:
            return
        raise CommunicationError("Configure a delivery-capable email backend and sender before sending.")
    if backend == "django.core.mail.backends.smtp.EmailBackend":
        if not settings.EMAIL_HOST or not (settings.EMAIL_USE_TLS or settings.EMAIL_USE_SSL):
            raise CommunicationError("Configure SMTP with TLS or SSL before sending.")


@transaction.atomic
def create_draft(*, organization, actor, kind, party_id, subject, body):
    _authorize(organization, actor)
    from commerce.models import Party
    if kind not in {OutboundMessage.Kind.CUSTOMER, OutboundMessage.Kind.SUPPLIER}:
        raise CommunicationError("Choose a customer or supplier message type.")
    expected = Party.Kind.CUSTOMER if kind == OutboundMessage.Kind.CUSTOMER else Party.Kind.SUPPLIER
    party = Party.objects.filter(organization=organization, pk=party_id, kind=expected, is_archived=False).first()
    if party is None or not party.email:
        raise CommunicationError("Choose an active customer or supplier with an email address in this workspace.")
    message = OutboundMessage(
        organization=organization,
        party=party,
        kind=kind,
        recipient_name_snapshot=party.name,
        recipient_email_snapshot=party.email.strip(),
        subject=subject.strip(),
        body=body.strip(),
        created_by=actor,
    )
    try:
        message.full_clean()
    except ValidationError as exc:
        raise CommunicationError("Review the recipient and message fields and try again.") from exc
    message.save()
    return message


@transaction.atomic
def approve_message(*, organization, actor, message_id, acknowledged, basis):
    _authorize(organization, actor)
    message = OutboundMessage.objects.select_for_update().filter(organization=organization, pk=message_id).first()
    if message is None:
        raise CommunicationError("Message is unavailable.")
    if message.status != OutboundMessage.Status.DRAFT:
        raise CommunicationError("Only a draft message can be approved.")
    from commerce.models import Party
    party = Party.objects.select_for_update().filter(
        organization=organization, pk=message.party_id, is_archived=False,
    ).first()
    if party is None or not party.email or party.email.strip().lower() != message.recipient_email_snapshot.strip().lower():
        raise CommunicationError("The contact email changed or is unavailable. Create a new draft to review the current address.")
    if acknowledged is not True or not str(basis or "").strip():
        raise CommunicationError("Confirm permission to contact the recipient and record a basis or reference.")
    message.approval_acknowledged = True
    message.approval_basis = str(basis).strip()[:180]
    message.approved_by = actor
    message.approved_at = timezone.now()
    message.status = OutboundMessage.Status.APPROVED
    message.save(update_fields=("approval_acknowledged", "approval_basis", "approved_by", "approved_at", "status", "updated_at"))
    return message


@transaction.atomic
def cancel_message(*, organization, actor, message_id):
    _authorize(organization, actor)
    message = OutboundMessage.objects.select_for_update().filter(organization=organization, pk=message_id).first()
    if message is None:
        raise CommunicationError("Message is unavailable.")
    if message.status not in {OutboundMessage.Status.DRAFT, OutboundMessage.Status.APPROVED, OutboundMessage.Status.FAILED}:
        raise CommunicationError("This message can no longer be cancelled.")
    message.status = OutboundMessage.Status.CANCELLED
    message.save(update_fields=("status", "updated_at"))
    return message


def dispatch_message(*, organization, actor, message_id):
    _authorize(organization, actor)
    with transaction.atomic():
        message = OutboundMessage.objects.select_for_update().filter(organization=organization, pk=message_id).first()
        if message is None:
            raise CommunicationError("Message is unavailable.")
        if message.status == OutboundMessage.Status.SENT:
            return message, False
        if message.status == OutboundMessage.Status.SENDING:
            return message, False
        if message.status not in {OutboundMessage.Status.APPROVED, OutboundMessage.Status.FAILED}:
            raise CommunicationError("Approve this message before sending it.")
        ensure_delivery_enabled()
        from commerce.models import Party
        party = Party.objects.select_for_update().filter(
            organization=organization, pk=message.party_id, is_archived=False,
        ).first()
        if party is None or not party.email or party.email.strip().lower() != message.recipient_email_snapshot.strip().lower():
            raise CommunicationError("The contact email changed or is unavailable. Create and approve a new draft before sending.")
        message.status = OutboundMessage.Status.SENDING
        message.attempt_count += 1
        message.last_attempt_started_at = timezone.now()
        message.last_failure_code = ""
        message.save(update_fields=("status", "attempt_count", "last_attempt_started_at", "last_failure_code", "updated_at"))
        attempt = DeliveryAttempt.objects.create(message=message, attempt_number=message.attempt_count)

    # Do not hold a database transaction while waiting on an email provider.
    # A crash after provider acceptance but before persistence is explicitly
    # treated as ambiguous and may need a human to check delivery before retry.
    try:
        delivered = EmailMessage(
            subject=message.subject,
            body=message.body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[message.recipient_email_snapshot],
        ).send(fail_silently=False)
        if delivered != 1:
            raise RuntimeError("backend_did_not_confirm_one_message")
    except Exception as exc:
        failure_code = type(exc).__name__[:64] or "DeliveryError"
        logger.error("Outbound email failed (message_id=%s, error_type=%s)", message.pk, failure_code)
        with transaction.atomic():
            locked = OutboundMessage.objects.select_for_update().get(pk=message.pk)
            locked.status = OutboundMessage.Status.FAILED
            locked.last_failure_code = failure_code
            locked.save(update_fields=("status", "last_failure_code", "updated_at"))
            attempt.status = DeliveryAttempt.Status.FAILED
            attempt.failure_code = failure_code
            attempt.finished_at = timezone.now()
            attempt.save(update_fields=("status", "failure_code", "finished_at"))
        raise CommunicationError("Delivery failed. The message remains in the outbox and can be reviewed before retrying.") from exc

    with transaction.atomic():
        locked = OutboundMessage.objects.select_for_update().get(pk=message.pk)
        locked.status = OutboundMessage.Status.SENT
        locked.sent_at = timezone.now()
        locked.last_failure_code = ""
        locked.save(update_fields=("status", "sent_at", "last_failure_code", "updated_at"))
        attempt.status = DeliveryAttempt.Status.SENT
        attempt.finished_at = locked.sent_at
        attempt.save(update_fields=("status", "finished_at"))
        message = locked
    return message, True


@transaction.atomic
def recover_stale_sending(*, now=None, older_than=timedelta(minutes=10)):
    """Mark crashed in-flight requests ambiguous; never resends automatically."""
    cutoff = (now or timezone.now()) - older_than
    messages = list(OutboundMessage.objects.select_for_update(
        skip_locked=connection.features.has_select_for_update_skip_locked,
    ).filter(
        status=OutboundMessage.Status.SENDING,
        last_attempt_started_at__lt=cutoff,
    ).order_by("pk")[:100])
    count = 0
    for message in messages:
        message.status = OutboundMessage.Status.FAILED
        message.last_failure_code = "DeliveryStateUnknown"
        message.save(update_fields=("status", "last_failure_code", "updated_at"))
        attempt = message.attempts.filter(status=DeliveryAttempt.Status.SENDING).order_by("-attempt_number").first()
        if attempt:
            attempt.status = DeliveryAttempt.Status.INTERRUPTED
            attempt.failure_code = "DeliveryStateUnknown"
            attempt.finished_at = now or timezone.now()
            attempt.save(update_fields=("status", "failure_code", "finished_at"))
        count += 1
    return count
