from django.contrib.auth.models import User
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Organization
from .dashboard_tasks import ageing_quote_followup_tasks, open_enquiry_tasks, overdue_purchase_delivery_tasks
from .models import Party, Quote, SalesEnquiry, PurchaseOrder, PurchaseOrderLine
from .services import CommerceError, accept_quote, mark_quote_sent


class EnquiryDashboardTaskTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="enquiry-task-owner",password="test-pass-12345")
        self.organization=Organization.objects.create(name="Enquiry task workspace")
        Membership.objects.create(user=self.user,organization=self.organization,role=Membership.Role.OWNER)

    def test_open_enquiries_are_queued_high_priority_first_and_closed_excluded(self):
        normal=SalesEnquiry.objects.create(organization=self.organization,subject="Routine request",
            details="Need quote.",created_by=self.user)
        high=SalesEnquiry.objects.create(organization=self.organization,subject="Urgent restock",
            details="Need quote urgently.",priority=SalesEnquiry.Priority.HIGH,created_by=self.user)
        in_progress=SalesEnquiry.objects.create(organization=self.organization,subject="Continue sourcing",
            details="Supplier details pending.",status=SalesEnquiry.Status.IN_PROGRESS,created_by=self.user)
        closed=SalesEnquiry.objects.create(organization=self.organization,subject="Handled request",
            details="Done.",status=SalesEnquiry.Status.CLOSED,created_by=self.user)

        tasks=open_enquiry_tasks(self.organization)

        self.assertEqual(len(tasks),3)
        self.assertIn(f"Enquiry #{high.pk}",tasks[0]["details"])
        self.assertEqual(tasks[0]["title"],"Process customer enquiry")
        self.assertIn("High priority",tasks[0]["details"])
        self.assertEqual(tasks[2]["title"],"Continue customer enquiry")
        self.assertIn(f"Enquiry #{in_progress.pk}",tasks[2]["details"])
        self.assertNotIn(f"Enquiry #{closed.pk}"," ".join(task["details"] for task in tasks))
        self.assertIn(f"/commerce/enquiries/{normal.pk}/",[task["href"] for task in tasks])

    def test_tasks_are_tenant_scoped_and_bounded(self):
        foreign=Organization.objects.create(name="Other enquiry task workspace")
        foreign_user=User.objects.create_user(username="foreign-enquiry-task-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        SalesEnquiry.objects.create(organization=foreign,subject="Private enquiry",details="Private.",created_by=foreign_user)
        for number in range(10):
            SalesEnquiry.objects.create(organization=self.organization,subject=f"Request {number}",details="Need help.",created_by=self.user)

        tasks=open_enquiry_tasks(self.organization)

        self.assertEqual(len(tasks),8)
        self.assertNotIn("Private enquiry"," ".join(task["details"] for task in tasks))


class AgeingQuoteFollowupTaskTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="quote-followup-owner",password="test-pass-12345")
        self.organization=Organization.objects.create(name="Quote followup workspace")
        Membership.objects.create(user=self.user,organization=self.organization,role=Membership.Role.OWNER)
        self.customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Local customer")

    def test_only_old_sent_quotes_in_this_workspace_are_flagged_for_review(self):
        now=timezone.now()
        aged=Quote.objects.create(organization=self.organization,customer=self.customer,created_by=self.user,status=Quote.Status.SENT)
        Quote.objects.filter(pk=aged.pk).update(created_at=now-timedelta(days=8))
        recent=Quote.objects.create(organization=self.organization,customer=self.customer,created_by=self.user,status=Quote.Status.SENT)
        draft=Quote.objects.create(organization=self.organization,customer=self.customer,created_by=self.user,status=Quote.Status.DRAFT)
        foreign_org=Organization.objects.create(name="Foreign quote workspace")
        foreign_customer=Party.objects.create(organization=foreign_org,kind=Party.Kind.CUSTOMER,name="Private customer")
        foreign_quote=Quote.objects.create(organization=foreign_org,customer=foreign_customer,created_by=self.user,status=Quote.Status.SENT)
        Quote.objects.filter(pk=foreign_quote.pk).update(created_at=now-timedelta(days=10))

        tasks=ageing_quote_followup_tasks(self.organization,now=now)

        self.assertEqual(len(tasks),1)
        self.assertIn(f"Quote #{aged.pk}",tasks[0]["details"])
        self.assertEqual(tasks[0]["title"],"Follow up on quotation")
        self.assertEqual(tasks[0]["href"],"/commerce/quotes/")
        self.assertNotIn(str(recent.pk),tasks[0]["details"])
        self.assertNotIn(str(draft.pk),tasks[0]["details"])

    def test_legacy_sent_quotes_fall_back_to_creation_time(self):
        now=timezone.now()
        legacy=Quote.objects.create(organization=self.organization,customer=self.customer,created_by=self.user,status=Quote.Status.SENT)
        Quote.objects.filter(pk=legacy.pk).update(created_at=now-timedelta(days=8))

        tasks=ageing_quote_followup_tasks(self.organization,now=now)

        self.assertEqual(len(tasks),1)
        self.assertIn(f"Quote #{legacy.pk}",tasks[0]["details"])

    def test_newly_sent_old_draft_ages_from_send_time_and_sent_transition_is_one_way(self):
        now=timezone.now()
        quote=Quote.objects.create(organization=self.organization,customer=self.customer,created_by=self.user,status=Quote.Status.DRAFT)
        Quote.objects.filter(pk=quote.pk).update(created_at=now-timedelta(days=30))
        quote.refresh_from_db()

        sent=mark_quote_sent(organization=self.organization,actor=self.user,quote=quote)

        self.assertEqual(sent.status,Quote.Status.SENT)
        self.assertGreaterEqual(sent.sent_at,now-timedelta(seconds=2))
        self.assertEqual(ageing_quote_followup_tasks(self.organization,now=now),[])
        with self.assertRaisesMessage(CommerceError,"Only draft quotes can be marked as sent."):
            mark_quote_sent(organization=self.organization,actor=self.user,quote=sent)
        sent.refresh_from_db()
        recorded=sent.sent_at
        self.assertEqual(ageing_quote_followup_tasks(self.organization,now=now+timedelta(days=8))[0]["details"],
                         f"{self.customer.name} · Quote #{sent.pk} · sent at least 7 days ago")

        accepted=accept_quote(organization=self.organization,actor=self.user,quote=sent)
        self.assertEqual(accepted.status,Quote.Status.ACCEPTED)
        self.assertEqual(accepted.sent_at,recorded)

    def test_ageing_followup_is_read_only_and_bounded(self):
        now=timezone.now()
        for number in range(10):
            quote=Quote.objects.create(organization=self.organization,customer=self.customer,created_by=self.user,status=Quote.Status.SENT)
            Quote.objects.filter(pk=quote.pk).update(created_at=now-timedelta(days=9+number))
        before=Quote.objects.count()

        tasks=ageing_quote_followup_tasks(self.organization,now=now)

        self.assertEqual(len(tasks),8)
        self.assertEqual(Quote.objects.count(),before)


class OverduePurchaseDeliveryTaskTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="po-followup-owner",password="test-pass-12345")
        self.organization=Organization.objects.create(name="PO followup workspace")
        Membership.objects.create(user=self.user,organization=self.organization,role=Membership.Role.OWNER)
        self.supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Local supplier")

    def make_order(self,*,status=PurchaseOrder.Status.APPROVED,expected=None,received="0",suffix=""):
        from catalog.models import StockLocation, Category
        from catalog.services import create_product
        location,_=StockLocation.objects.get_or_create(organization=self.organization,code="MAIN",defaults={"name":"Main"})
        category,_=Category.objects.get_or_create(organization=self.organization,code_prefix="PAR",defaults={"name":"Parts"})
        product=create_product(organization=self.organization,actor=self.user,category=category,
            name=f"Filter {suffix or 'A'}",existing_code=f"FILTER{suffix or 'A'}")
        order=PurchaseOrder.objects.create(organization=self.organization,supplier=self.supplier,location=location,
            status=status,expected_delivery_date=expected)
        PurchaseOrderLine.objects.create(order=order,product=product,quantity="5",quantity_received=received)
        return order

    def test_only_overdue_open_purchase_orders_in_this_workspace_are_flagged(self):
        from datetime import date, timedelta
        today=date(2026,12,21)
        aged=self.make_order(expected=today-timedelta(days=1),received="2",suffix="A")
        self.make_order(expected=today, suffix="B")
        self.make_order(status=PurchaseOrder.Status.RECEIVED,expected=today-timedelta(days=2),received="5",suffix="C")
        self.make_order(status=PurchaseOrder.Status.CANCELLED,expected=today-timedelta(days=2),suffix="D")
        self.make_order(expected=None,suffix="E")
        foreign_org=Organization.objects.create(name="Foreign PO followup workspace")
        foreign_supplier=Party.objects.create(organization=foreign_org,kind=Party.Kind.SUPPLIER,name="Private supplier")
        from catalog.models import StockLocation, Category
        from catalog.services import create_product
        foreign_user=User.objects.create_user(username="foreign-po-followup-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign_org,role=Membership.Role.OWNER)
        location=StockLocation.objects.create(organization=foreign_org,name="Foreign",code="FOREIGN")
        category=Category.objects.create(organization=foreign_org,name="Foreign parts",code_prefix="FOR")
        product=create_product(organization=foreign_org,actor=foreign_user,category=category,name="Private item",existing_code="PRIVATE")
        foreign=PurchaseOrder.objects.create(organization=foreign_org,supplier=foreign_supplier,location=location,
            status=PurchaseOrder.Status.APPROVED,expected_delivery_date=today-timedelta(days=10))
        PurchaseOrderLine.objects.create(order=foreign,product=product,quantity="1")

        tasks=overdue_purchase_delivery_tasks(self.organization,today=today)

        self.assertEqual(len(tasks),1)
        self.assertEqual(tasks[0]["title"],"Check overdue supplier delivery")
        self.assertIn(f"PO #{aged.pk}",tasks[0]["details"])
        self.assertEqual(tasks[0]["href"],"/commerce/purchases/")
        self.assertNotIn("Private supplier"," ".join(task["details"] for task in tasks))

    def test_overdue_purchase_delivery_tasks_are_bounded(self):
        from datetime import date, timedelta
        today=date(2026,12,21)
        for number in range(10):
            self.make_order(expected=today-timedelta(days=number+1),suffix=str(number))
        self.assertEqual(len(overdue_purchase_delivery_tasks(self.organization,today=today)),8)


class PurchaseOrderExpectedDeliveryViewTests(TestCase):
    def setUp(self):
        from catalog.models import Category, StockLocation
        from catalog.services import create_product
        self.user=User.objects.create_user(username="po-eta-manager",password="test-pass-12345")
        self.organization=Organization.objects.create(name="PO ETA workspace")
        Membership.objects.create(user=self.user,organization=self.organization,role=Membership.Role.MANAGER)
        self.location=StockLocation.objects.create(organization=self.organization,name="Main",code="MAIN")
        self.category=Category.objects.create(organization=self.organization,name="Parts",code_prefix="PAR")
        self.product=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Filter",existing_code="FILTER-ETA")
        self.supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Local supplier")
        self.order=PurchaseOrder.objects.create(organization=self.organization,supplier=self.supplier,
            location=self.location,status=PurchaseOrder.Status.APPROVED)
        PurchaseOrderLine.objects.create(order=self.order,product=self.product,quantity="5")
        self.url=reverse("purchase_order_expected_delivery_update",args=(self.order.pk,))
        self.client.force_login(self.user)

    def test_manager_can_set_and_clear_eta_only_for_an_open_approved_order(self):
        list_response=self.client.get(reverse("purchase_order_list"))
        self.assertContains(list_response,"Supplier expected delivery date")
        response=self.client.post(self.url,{"expected_delivery_date":"2026-12-31"})
        self.assertEqual(response.status_code,302)
        self.order.refresh_from_db()
        self.assertEqual(str(self.order.expected_delivery_date),"2026-12-31")
        response=self.client.post(self.url,{"expected_delivery_date":""})
        self.assertEqual(response.status_code,302)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.expected_delivery_date)

    def test_invalid_foreign_draft_and_non_manager_changes_are_rejected(self):
        response=self.client.post(self.url,{"expected_delivery_date":"not-a-date"})
        self.assertEqual(response.status_code,302)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.expected_delivery_date)

        self.order.status=PurchaseOrder.Status.DRAFT
        self.order.save(update_fields=("status",))
        self.client.post(self.url,{"expected_delivery_date":"2026-12-31"})
        self.order.refresh_from_db()
        self.assertIsNone(self.order.expected_delivery_date)

        foreign=Organization.objects.create(name="Foreign PO ETA workspace")
        foreign_user=User.objects.create_user(username="foreign-po-eta-manager",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.MANAGER)
        self.client.force_login(foreign_user)
        self.assertEqual(self.client.post(self.url,{"expected_delivery_date":"2026-12-31"}).status_code,404)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.expected_delivery_date)

        readonly=User.objects.create_user(username="po-eta-readonly",password="test-pass-12345")
        Membership.objects.create(user=readonly,organization=self.organization,role=Membership.Role.READ_ONLY)
        self.client.force_login(readonly)
        self.client.post(self.url,{"expected_delivery_date":"2026-12-31"})
        self.order.refresh_from_db()
        self.assertIsNone(self.order.expected_delivery_date)
