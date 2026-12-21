from datetime import timedelta

from django.contrib.auth.models import User
from django.core import mail
from django.core.mail.backends.base import BaseEmailBackend
from django.core.exceptions import ValidationError
from django.core.management import call_command, CommandError
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from django.db import close_old_connections, connections

from accounts.models import Membership, Organization
from commerce.models import Party, SalesEnquiry, SalesOrder, SalesOrderLine
from catalog.models import Category, Product
from catalog.services import create_product
from inventory.models import StockLocation
from .models import DeliveryAttempt, OutboundMessage
from .services import (
    CommunicationError,
    approve_message,
    create_draft,
    dispatch_message,
    recover_stale_sending,
)


class BrokenOutboundBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        raise OSError("private-recipient@example.test provider rejected request")


@override_settings(DEBUG=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="test@example.test")
class OutboundMessageTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="outbox-owner", password="Outbox-test-pass-12345")
        self.staff = User.objects.create_user(username="outbox-staff", password="Outbox-test-pass-12345")
        self.organization = Organization.objects.create(name="Outbox tenant")
        Membership.objects.create(user=self.owner, organization=self.organization, role=Membership.Role.OWNER)
        Membership.objects.create(user=self.staff, organization=self.organization, role=Membership.Role.STAFF)
        self.customer = Party.objects.create(organization=self.organization, kind=Party.Kind.CUSTOMER,
            name="Apex Customer", email="buyer@example.test")
        self.client = Client()
        self.client.force_login(self.owner)

    def draft(self, *, actor=None):
        return create_draft(organization=self.organization, actor=actor or self.owner,
            kind=OutboundMessage.Kind.CUSTOMER, party_id=self.customer.pk,
            subject="Order update", body="Your order is ready for collection.")

    def approve(self, message):
        return approve_message(organization=self.organization, actor=self.owner, message_id=message.pk,
            acknowledged=True, basis="Customer requested order updates; ticket CX-17")

    def test_get_pages_and_staff_viewing_never_send_and_tenant_scope_is_enforced(self):
        message = self.draft()
        for url in (reverse("communications_list"), reverse("communications_detail", args=[message.pk])):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("communications_detail", args=[message.pk])).status_code, 200)
        self.assertRedirects(self.client.post(reverse("communications_create"), {}), reverse("dashboard"))
        with self.assertRaises(CommunicationError):
            approve_message(organization=self.organization, actor=self.staff, message_id=message.pk,
                acknowledged=True, basis="Not authorized")
        with self.assertRaises(CommunicationError):
            dispatch_message(organization=self.organization, actor=self.staff, message_id=message.pk)
        other = Organization.objects.create(name="Other outbox tenant")
        other_user = User.objects.create_user(username="other-outbox-owner", password="Outbox-test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("communications_detail", args=[message.pk])).status_code, 404)
        self.assertEqual(len(mail.outbox), 0)

    def test_sales_order_context_prefills_a_customer_update_without_creating_or_sending(self):
        category = Category.objects.create(organization=self.organization, name="Message parts", code_prefix="MSG")
        product = create_product(organization=self.organization, actor=self.owner, category=category, name="Air filter")
        location = StockLocation.objects.create(organization=self.organization, name="Main", code="MAIN")
        order = SalesOrder.objects.create(organization=self.organization, customer=self.customer,
            location=location, created_by=self.owner)
        SalesOrderLine.objects.create(order=order, product=product, description="Engine air filter",
            quantity="2.000", unit_price="4.00")

        response = self.client.get(reverse("communications_create"), {"sales_order": order.pk})
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(form.initial["party"], self.customer.pk)
        self.assertEqual(form.initial["subject"], f"Update about sales order #{order.pk}")
        self.assertContains(response, "Engine air filter: 2.000 each")
        self.assertEqual(OutboundMessage.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        foreign_org = Organization.objects.create(name="Private order tenant")
        foreign_user = User.objects.create_user(username="private-order-owner", password="Outbox-test-pass-12345")
        Membership.objects.create(user=foreign_user, organization=foreign_org, role=Membership.Role.OWNER)
        foreign_party = Party.objects.create(organization=foreign_org, kind=Party.Kind.CUSTOMER,
            name="Private customer", email="private@example.test")
        foreign_location = StockLocation.objects.create(organization=foreign_org, name="Private", code="PRIV")
        foreign_order = SalesOrder.objects.create(organization=foreign_org, customer=foreign_party,
            location=foreign_location, created_by=foreign_user)
        self.assertEqual(self.client.get(reverse("communications_create"), {"sales_order": foreign_order.pk}).status_code, 404)
        self.assertEqual(OutboundMessage.objects.count(), 0)

    def test_open_enquiry_prefills_safe_response_and_get_is_read_only(self):
        enquiry = SalesEnquiry.objects.create(organization=self.organization, customer=self.customer,
            contact_name="Jane Buyer", contact_email=" BUYER@example.test ", subject="Brake pads",
            details="Need a set for our fleet.", created_by=self.owner)
        detail = self.client.get(reverse("enquiry_detail", args=(enquiry.pk,)))
        self.assertContains(detail, f"?sales_enquiry={enquiry.pk}")
        before = list(OutboundMessage.objects.values_list("pk", "subject", "body"))
        response = self.client.get(reverse("communications_create"), {"sales_enquiry": enquiry.pk})
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(form.initial["party"], self.customer.pk)
        self.assertEqual(form.initial["subject"], f"Thank you for your enquiry #{enquiry.pk}")
        self.assertIn("reviewing the details", form.initial["body"])
        self.assertIn("Jane Buyer", form.initial["body"])
        self.assertNotIn("available", form.initial["body"].casefold())
        self.assertNotIn("confirmed", form.initial["body"].casefold())
        self.assertEqual(list(OutboundMessage.objects.values_list("pk", "subject", "body")), before)
        self.assertEqual(OutboundMessage.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        saved = self.client.post(reverse("communications_create"), {
            "kind": OutboundMessage.Kind.CUSTOMER,
            "party": str(self.customer.pk),
            "subject": form.initial["subject"],
            "body": form.initial["body"],
        })
        self.assertEqual(saved.status_code, 302)
        draft = OutboundMessage.objects.get()
        self.assertEqual(draft.status, OutboundMessage.Status.DRAFT)
        self.assertEqual(len(mail.outbox), 0)

    def test_enquiry_response_prefill_rejects_foreign_unlinked_inactive_mismatched_and_closed(self):
        other = Organization.objects.create(name="Private enquiry tenant")
        other_user = User.objects.create_user(username="private-enquiry-owner", password="Outbox-test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        foreign_party = Party.objects.create(organization=other, kind=Party.Kind.CUSTOMER,
            name="Private customer", email="private@example.test")
        cases = [
            SalesEnquiry.objects.create(organization=other, customer=foreign_party, contact_email=foreign_party.email,
                subject="Private", details="", created_by=other_user),
            SalesEnquiry.objects.create(organization=self.organization, contact_email="buyer@example.test",
                subject="Unlinked", details="", created_by=self.owner),
            SalesEnquiry.objects.create(organization=self.organization, customer=self.customer,
                contact_email="different@example.test", subject="Mismatch", details="", created_by=self.owner),
            SalesEnquiry.objects.create(organization=self.organization, customer=self.customer,
                contact_email="", subject="Missing enquiry contact", details="", created_by=self.owner),
            SalesEnquiry.objects.create(organization=self.organization, customer=self.customer,
                contact_email="buyer@example.test", subject="Closed", details="", created_by=self.owner,
                status=SalesEnquiry.Status.CLOSED),
            SalesEnquiry.objects.create(organization=self.organization, customer=self.customer,
                contact_email="buyer@example.test", subject="Quoted", details="", created_by=self.owner,
                status=SalesEnquiry.Status.QUOTED),
        ]
        archived = Party.objects.create(organization=self.organization, kind=Party.Kind.CUSTOMER,
            name="Archived", email="archived@example.test", is_archived=True)
        cases.append(SalesEnquiry.objects.create(organization=self.organization, customer=archived,
            contact_email=archived.email, subject="Inactive", details="", created_by=self.owner))
        no_customer_email = Party.objects.create(organization=self.organization, kind=Party.Kind.CUSTOMER,
            name="No email", email="")
        cases.append(SalesEnquiry.objects.create(organization=self.organization, customer=no_customer_email,
            contact_email="contact@example.test", subject="Missing customer email", details="", created_by=self.owner))
        for enquiry in cases:
            with self.subTest(enquiry=enquiry.pk, subject=enquiry.subject):
                self.assertEqual(self.client.get(reverse("communications_create"),
                    {"sales_enquiry": enquiry.pk}).status_code, 404)
        self.assertEqual(OutboundMessage.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.client.get(reverse("communications_create"), {
            "sales_order": 1, "sales_enquiry": 1,
        }).status_code, 404)

    @override_settings(OUTBOUND_EMAIL_ENABLED=False)
    def test_approval_does_not_send_and_default_off_gate_stops_dispatch(self):
        message = self.approve(self.draft())
        self.assertEqual(message.status, OutboundMessage.Status.APPROVED)
        with self.assertRaisesMessage(CommunicationError, "disabled by configuration"):
            dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        self.assertEqual(OutboundMessage.objects.get(pk=message.pk).status, OutboundMessage.Status.APPROVED)
        self.assertEqual(message.attempts.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_enabled_production_configuration_rejects_locmem_backend(self):
        message = self.approve(self.draft())
        with self.settings(DEBUG=False, OUTBOUND_EMAIL_ENABLED=True):
            with self.assertRaisesMessage(CommunicationError, "delivery-capable"):
                dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        self.assertEqual(message.attempts.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(OUTBOUND_EMAIL_ENABLED=True)
    def test_success_is_idempotent_and_sent_snapshot_cannot_be_changed(self):
        message = self.approve(self.draft())
        sent, delivered = dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        self.assertTrue(delivered)
        self.assertEqual(sent.status, OutboundMessage.Status.SENT)
        self.assertEqual(sent.attempt_count, 1)
        self.assertEqual(mail.outbox[0].to, ["buyer@example.test"])
        repeated, delivered_again = dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        self.assertFalse(delivered_again)
        self.assertEqual(repeated.status, OutboundMessage.Status.SENT)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(sent.attempts.get().status, DeliveryAttempt.Status.SENT)
        sent.subject = "changed after delivery"
        with self.assertRaisesMessage(ValidationError, "immutable"):
            sent.save()
        with self.assertRaises(ValidationError):
            OutboundMessage.objects.filter(pk=sent.pk).delete()

    @override_settings(OUTBOUND_EMAIL_ENABLED=True, EMAIL_BACKEND="communications.tests.BrokenOutboundBackend")
    def test_failure_is_privacy_safe_and_manager_retry_records_a_second_attempt(self):
        message = self.approve(self.draft())
        with self.assertRaisesMessage(CommunicationError, "can be reviewed before retrying"):
            dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        message.refresh_from_db()
        self.assertEqual(message.status, OutboundMessage.Status.FAILED)
        self.assertEqual(message.last_failure_code, "OSError")
        self.assertNotIn("private-recipient", message.last_failure_code)
        self.assertEqual(list(message.attempts.values_list("status", flat=True)), [DeliveryAttempt.Status.FAILED])
        with self.settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            sent, delivered = dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        self.assertTrue(delivered)
        self.assertEqual(sent.status, OutboundMessage.Status.SENT)
        self.assertEqual(list(sent.attempts.values_list("status", flat=True)), [DeliveryAttempt.Status.FAILED, DeliveryAttempt.Status.SENT])
        self.assertEqual(len(mail.outbox), 1)

    def test_cannot_send_unapproved_or_wrong_party_kind(self):
        message = self.draft()
        with override_settings(OUTBOUND_EMAIL_ENABLED=True):
            with self.assertRaisesMessage(CommunicationError, "Approve this message"):
                dispatch_message(organization=self.organization, actor=self.owner, message_id=message.pk)
        supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER,
            name="Supplier", email="supplier@example.test")
        with self.assertRaises(CommunicationError):
            create_draft(organization=self.organization, actor=self.owner, kind=OutboundMessage.Kind.CUSTOMER,
                party_id=supplier.pk, subject="Wrong kind", body="Message")

    def test_contact_email_change_after_draft_requires_new_review(self):
        message = self.draft()
        self.customer.email = "updated@example.test"
        self.customer.save(update_fields=("email",))
        with self.assertRaisesMessage(CommunicationError, "Create a new draft"):
            self.approve(message)
        self.assertEqual(message.status, OutboundMessage.Status.DRAFT)
        self.assertEqual(len(mail.outbox), 0)

    def test_stale_attempt_is_marked_ambiguous_without_automatic_resend(self):
        message = self.approve(self.draft())
        message.status = OutboundMessage.Status.SENDING
        message.attempt_count = 1
        message.last_attempt_started_at = timezone.now() - timedelta(hours=1)
        message.save(update_fields=("status", "attempt_count", "last_attempt_started_at", "updated_at"))
        DeliveryAttempt.objects.create(message=message, attempt_number=1)
        self.assertEqual(recover_stale_sending(now=timezone.now()), 1)
        message.refresh_from_db()
        self.assertEqual(message.status, OutboundMessage.Status.FAILED)
        self.assertEqual(message.last_failure_code, "DeliveryStateUnknown")
        self.assertEqual(message.attempts.get().status, DeliveryAttempt.Status.INTERRUPTED)
        self.assertEqual(len(mail.outbox), 0)

    def test_bounded_worker_delivers_only_approved_messages_and_never_retries(self):
        message = self.approve(self.draft())
        with self.assertRaises(CommandError):
            call_command("send_approved_outbound_messages", verbosity=0)
        self.assertEqual(len(mail.outbox), 0)
        with self.settings(OUTBOUND_EMAIL_ENABLED=True):
            call_command("send_approved_outbound_messages", limit=1, verbosity=0)
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(OutboundMessage.objects.get(pk=message.pk).status, OutboundMessage.Status.SENT)
            call_command("send_approved_outbound_messages", limit=1, verbosity=0)
            self.assertEqual(len(mail.outbox), 1)
        with self.assertRaises(CommandError):
            call_command("send_approved_outbound_messages", limit=101, verbosity=0)


@skipUnlessDBFeature("has_select_for_update")
@override_settings(DEBUG=True, OUTBOUND_EMAIL_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="test@example.test")
class OutboundMessagePostgresConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.owner = User.objects.create_user(username="outbox-race-owner", password="Outbox-test-pass-12345")
        self.organization = Organization.objects.create(name="Outbox race tenant")
        Membership.objects.create(user=self.owner, organization=self.organization, role=Membership.Role.OWNER)
        self.customer = Party.objects.create(organization=self.organization, kind=Party.Kind.CUSTOMER,
            name="Race customer", email="race-customer@example.test")
        self.message = create_draft(organization=self.organization, actor=self.owner,
            kind=OutboundMessage.Kind.CUSTOMER, party_id=self.customer.pk,
            subject="One delivery", body="One idempotent attempt.")
        approve_message(organization=self.organization, actor=self.owner, message_id=self.message.pk,
            acknowledged=True, basis="Customer-requested update")

    def test_concurrent_send_requests_create_only_one_provider_submission(self):
        barrier = Barrier(2)

        def send_once():
            close_old_connections()
            try:
                actor = User.objects.get(pk=self.owner.pk)
                barrier.wait(timeout=5)
                _, sent = dispatch_message(organization=self.organization, actor=actor, message_id=self.message.pk)
                return sent
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: send_once(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(DeliveryAttempt.objects.filter(message=self.message).count(), 1)
