import uuid
import csv
import io
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import patch
from django.db import connections
from django.core.management import call_command
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from accounts.models import Membership, Organization
from catalog.models import Category, Product, ProductCode, StockLocation
from catalog.services import create_product, update_product, lock_products_for_quantity_history
from .models import StockBalance, StockMovement, StockTransaction, StockReservation, ReorderRule, ReorderAlert, Stocktake, StocktakeLine, StocktakeCycle
from .services import IdempotencyConflict, InsufficientStock, StockError, apply_stock_transaction, reorder_recommendations, set_stock_count
from .stocktakes import create_stocktake, create_stocktake_cycle, record_stocktake_count, record_stocktake_counts, post_stocktake, restart_stocktake, cancel_stocktake
from .stocktake_csv import WORKSHEET_COLUMNS, record_stocktake_csv_counts, stocktake_worksheet_csv

class InventoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="operator", password="test-pass-12345")
        self.organization = Organization.objects.create(name="Alpha")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        category = Category.objects.create(organization=self.organization, name="Parts", code_prefix="PAR")
        self.product = create_product(organization=self.organization, actor=self.user, category=category, name="Oil Filter")
        self.location = StockLocation.objects.create(organization=self.organization, name="Main", code="MAIN")
        self.destination = StockLocation.objects.create(organization=self.organization, name="Branch", code="BRANCH")

    def apply(self, kind, key=None, changes=None, reason="Initial count"):
        return apply_stock_transaction(organization=self.organization, actor=self.user, product_id=self.product.pk, kind=kind, changes=changes or [(self.location, Decimal("10"))], reason=reason, idempotency_key=key or uuid.uuid4())

    def test_manual_quantity_service_rejects_stale_unit_snapshot_before_writing(self):
        Product.objects.filter(pk=self.product.pk).update(unit="box")
        with self.assertRaisesMessage(StockError, "product's unit changed"):
            apply_stock_transaction(organization=self.organization,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("2"))],reason="Old form",idempotency_key=uuid.uuid4(),expected_unit="each")
        self.assertFalse(StockTransaction.objects.exists())

    def test_stock_form_updates_hidden_snapshot_for_product_selection_and_scan(self):
        self.client.force_login(self.user)
        response=self.client.get(reverse("transaction_create"))
        self.assertContains(response,"data-unit-map")
        self.assertContains(response,"data-code-map")
        self.assertContains(response,"product_unit_snapshot.js")

    def test_stock_insights_show_recent_issue_totals_and_reorder_state_tenant_scoped(self):
        self.client.force_login(self.user)
        self.apply(StockTransaction.Kind.RECEIVE,changes=[(self.location,Decimal("12"))])
        self.apply(StockTransaction.Kind.ISSUE,changes=[(self.location,Decimal("-6"))],reason="Recorded customer issue")
        ReorderRule.objects.create(organization=self.organization,product=self.product,location=self.location,
            reorder_point=Decimal("7"),target_level=Decimal("14"))
        foreign=Organization.objects.create(name="Private insights")
        foreign_user=User.objects.create_user(username="insights-other",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Private part")
        foreign_location=StockLocation.objects.create(organization=foreign,name="Private",code="PRIV")
        apply_stock_transaction(organization=foreign,actor=foreign_user,product_id=foreign_product.pk,kind="receive",
            changes=[(foreign_location,Decimal("99"))],reason="Private",idempotency_key=uuid.uuid4())
        response=self.client.get(reverse("stock_insights"))
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"last 30 days")
        self.assertContains(response,"6.000 each")
        self.assertContains(response,"0.200 each/day")
        self.assertContains(response,"Below reorder point")
        self.assertNotContains(response,"Private part")

    def test_stock_insights_require_membership(self):
        response=Client().get(reverse("stock_insights"))
        self.assertEqual(response.status_code,302)

    def test_stock_insights_export_is_tenant_scoped_formula_safe_and_private(self):
        self.client.force_login(self.user)
        product=Product.objects.get(pk=self.product.pk)
        Product.objects.filter(pk=product.pk).update(name="=2+2")
        StockLocation.objects.filter(pk=self.location.pk).update(name="@warehouse")
        self.apply(StockTransaction.Kind.RECEIVE,changes=[(self.location,Decimal("8"))])
        self.apply(StockTransaction.Kind.ISSUE,changes=[(self.location,Decimal("-3"))],reason="Recorded issue")
        foreign=Organization.objects.create(name="Private stock insights")
        foreign_user=User.objects.create_user(username="private-insights-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Private",code_prefix="PRI")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Secret stock")
        foreign_location=StockLocation.objects.create(organization=foreign,name="Secret location",code="SECR")
        apply_stock_transaction(organization=foreign,actor=foreign_user,product_id=foreign_product.pk,kind="receive",
            changes=[(foreign_location,Decimal("90"))],reason="Private",idempotency_key=uuid.uuid4())

        response=self.client.get(reverse("stock_insights_export"))
        content=b"".join(response.streaming_content).decode("utf-8")

        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        self.assertEqual(response["X-Content-Type-Options"],"nosniff")
        self.assertIn("Historical recorded issue activity only; this is not a demand forecast.",content)
        self.assertIn("'=2+2",content)
        self.assertIn("'@warehouse",content)
        self.assertIn("3.000",content)
        self.assertNotIn("Secret stock",content)

    def test_reorder_rule_create_rejects_a_stale_unit_form(self):
        self.client.force_login(self.user)
        Product.objects.filter(pk=self.product.pk).update(unit="case")
        response=self.client.post(reverse("reorder_rule_create"),{"product":self.product.pk,"location":self.location.pk,
            "reorder_point":"2","target_level":"8","is_enabled":"on","expected_unit":"each"})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"out of date")
        self.assertFalse(ReorderRule.objects.exists())

    def test_receipt_and_issue_keep_balance_equal_to_signed_ledger(self):
        self.apply(StockTransaction.Kind.RECEIVE)
        self.apply(StockTransaction.Kind.ISSUE, changes=[(self.location, Decimal("-2.5"))], reason="Sale")
        balance = StockBalance.objects.get(product=self.product, location=self.location)
        self.assertEqual(balance.on_hand, Decimal("7.500"))
        self.assertEqual(sum(StockMovement.objects.values_list("quantity_delta", flat=True)), Decimal("7.500"))

    def test_insufficient_stock_rolls_back_transaction_and_balance(self):
        with self.assertRaises(InsufficientStock):
            self.apply(StockTransaction.Kind.ISSUE, changes=[(self.location, Decimal("-1"))], reason="Too many")
        self.assertFalse(StockBalance.objects.filter(product=self.product, location=self.location).exists())
        self.assertEqual(StockTransaction.objects.count(), 0)

    def test_stock_service_rejects_values_outside_decimal_storage_range(self):
        with self.assertRaises(StockError):
            self.apply(StockTransaction.Kind.RECEIVE, changes=[(self.location, Decimal("1000000000000000.000"))])
        self.assertEqual(StockTransaction.objects.count(),0)

    def test_replayed_key_does_not_deduct_twice_and_payload_mismatch_is_rejected(self):
        key = uuid.uuid4()
        first, created = self.apply(StockTransaction.Kind.RECEIVE, key=key)
        replay, replay_created = self.apply(StockTransaction.Kind.RECEIVE, key=key)
        self.assertTrue(created)
        self.assertFalse(replay_created)
        self.assertEqual(first.pk, replay.pk)
        self.assertEqual(StockBalance.objects.get(product=self.product, location=self.location).on_hand, Decimal("10.000"))
        with self.assertRaises(IdempotencyConflict):
            self.apply(StockTransaction.Kind.RECEIVE, key=key, changes=[(self.location, Decimal("12"))])

    def test_transfer_is_two_balanced_movements(self):
        self.apply(StockTransaction.Kind.RECEIVE)
        self.apply(StockTransaction.Kind.TRANSFER, changes=[(self.location, Decimal("-4")), (self.destination, Decimal("4"))], reason="Move stock")
        self.assertEqual(StockBalance.objects.get(product=self.product, location=self.location).on_hand, Decimal("6.000"))
        self.assertEqual(StockBalance.objects.get(product=self.product, location=self.destination).on_hand, Decimal("4.000"))
        transfers = StockMovement.objects.filter(kind__startswith="transfer")
        self.assertEqual(transfers.count(), 2)
        self.assertEqual(sum(transfers.values_list("quantity_delta", flat=True)), 0)

    def test_movement_ledger_export_is_tenant_scoped_and_formula_safe(self):
        self.apply(StockTransaction.Kind.RECEIVE,changes=[(self.location,Decimal("3"))],reason="=untrusted()")
        other=Organization.objects.create(name="Other tenant")
        other_user=User.objects.create_user(username="ledger-other",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Parts",code_prefix="OTH")
        product=create_product(organization=other,actor=other_user,category=category,name="Private stock",existing_code="OTHER1")
        location=StockLocation.objects.create(organization=other,name="Other",code="OTHER")
        apply_stock_transaction(organization=other,actor=other_user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("8"))],reason="Other tenant movement",idempotency_key=uuid.uuid4())
        self.client.force_login(self.user)
        response=self.client.get(reverse("movement_export"))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        self.assertIn("attachment",response["Content-Disposition"])
        content=b"".join(response.streaming_content).decode()
        rows=list(csv.reader(io.StringIO(content)))
        self.assertEqual(rows[0][0:5],["movement_id","transaction_id","created_at","transaction_kind","movement_kind"])
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[1][7:13],[self.product.primary_code,self.product.name,self.product.unit,self.location.code,self.location.name,"3.000"])
        self.assertEqual(rows[1][5],"'=untrusted()")
        self.assertNotIn("Private stock",content)

    def test_cross_tenant_location_and_actor_are_denied(self):
        other = Organization.objects.create(name="Other")
        other_location = StockLocation.objects.create(organization=other, name="Other", code="OTHER")
        with self.assertRaises(StockError):
            self.apply(StockTransaction.Kind.RECEIVE, changes=[(other_location, Decimal("1"))])
        stranger = User.objects.create_user(username="stranger", password="test-pass-12345")
        with self.assertRaises(StockError):
            apply_stock_transaction(organization=self.organization, actor=stranger, product_id=self.product.pk, kind="receive", changes=[(self.location, Decimal("1"))], reason="No membership", idempotency_key=uuid.uuid4())

    def test_read_only_member_cannot_post_stock(self):
        Membership.objects.filter(user=self.user, organization=self.organization).update(role=Membership.Role.READ_ONLY)
        self.client.force_login(self.user)
        response = self.client.post(reverse("transaction_create"), {})
        self.assertRedirects(response, reverse("dashboard"))
        self.assertEqual(StockTransaction.objects.count(), 0)

    def test_stock_form_get_includes_an_idempotency_key(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("transaction_create"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"]["idempotency_key"].value())
        prefilled=self.client.get(reverse("transaction_create"),{"product":self.product.pk})
        self.assertEqual(prefilled.context["form"]["product"].value(),self.product.pk)
        other=Organization.objects.create(name="Outside product")
        other_user=User.objects.create_user(username="outside-product",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Parts",code_prefix="OTH")
        foreign=create_product(organization=other,actor=other_user,category=category,name="Foreign")
        forged=self.client.get(reverse("transaction_create"),{"product":foreign.pk})
        self.assertIsNone(forged.context["form"]["product"].value())
        malformed=self.client.get(reverse("transaction_create"),{"product":"not-a-number"})
        self.assertEqual(malformed.status_code,200)
        self.assertIsNone(malformed.context["form"]["product"].value())

    def test_transaction_availability_preview_counts_reservations_and_scanned_aliases(self):
        from commerce.models import Party
        from commerce.services import create_order
        from catalog.models import ProductCode
        self.apply("receive",changes=[(self.location,Decimal("10"))])
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Preview customer")
        create_order(organization=self.organization,actor=self.user,customer=customer,location=self.location,
            lines=[(self.product.pk,"3.5","1.00")])
        ProductCode.objects.create(organization=self.organization,product=self.product,code="ALT-PREVIEW",source="alternate")
        self.client.force_login(self.user)
        response=self.client.get(reverse("transaction_availability"),{"scan_code":"ALT-PREVIEW","location":self.location.pk})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        self.assertEqual(response.json(),{"product":self.product.name,"unit":"each","on_hand":"10.000","reserved":"3.500","available":"6.500"})
        empty_product=create_product(organization=self.organization,actor=self.user,category=self.product.category,name="No stock")
        empty=self.client.get(reverse("transaction_availability"),{"product":empty_product.pk,"location":self.location.pk})
        self.assertEqual(empty.json()["available"],"0.000")
        other=Organization.objects.create(name="Private availability")
        other_user=User.objects.create_user(username="private-availability",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Private",code_prefix="PRI")
        foreign=create_product(organization=other,actor=other_user,category=category,name="Private stock")
        foreign_response=self.client.get(reverse("transaction_availability"),{"product":foreign.pk,"location":self.location.pk})
        self.assertEqual(foreign_response.status_code,404)
        self.assertEqual(foreign_response["Cache-Control"],"private, no-store")
        self.assertEqual(foreign_response["X-Content-Type-Options"],"nosniff")
        self.destination.is_active=False
        self.destination.save(update_fields=("is_active",))
        self.assertEqual(self.client.get(reverse("transaction_availability"),{"product":self.product.pk,"location":self.destination.pk}).status_code,404)

    def test_stock_mutation_requires_csrf(self):
        Membership.objects.filter(user=self.user, organization=self.organization).update(role=Membership.Role.OWNER)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = client.post(reverse("transaction_create"), {})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(StockTransaction.objects.count(), 0)

    def test_user_cannot_choose_unowned_product_or_location_in_form(self):
        other = Organization.objects.create(name="Other")
        other_user = User.objects.create_user(username="other", password="test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        other_category = Category.objects.create(organization=other, name="Parts", code_prefix="PAR")
        other_product = create_product(organization=other, actor=other_user, category=other_category, name="Private", existing_code="PRIVATE1")
        self.client.force_login(self.user)
        response = self.client.post(reverse("transaction_create"), {"kind": "receive", "product": other_product.pk, "source_location": self.location.pk, "quantity": "1", "reason": "Tampered", "idempotency_key": str(uuid.uuid4())})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockTransaction.objects.count(), 0)

    def test_negative_receive_issue_and_transfer_are_rejected_but_signed_adjustment_works(self):
        self.client.force_login(self.user)
        for kind in ("receive","issue","transfer"):
            payload={"kind":kind,"product":self.product.pk,"source_location":self.location.pk,
                "destination_location":self.destination.pk if kind=="transfer" else "",
                "quantity":"-2","reason":"Negative sign check","idempotency_key":str(uuid.uuid4())}
            response=self.client.post(reverse("transaction_create"),payload)
            self.assertEqual(response.status_code,200)
            self.assertIn("quantity",response.context["form"].errors)
        self.assertEqual(StockTransaction.objects.count(),0)
        self.apply("receive",changes=[(self.location,Decimal("5"))])
        response=self.client.post(reverse("transaction_create"),{
            "kind":"adjust","product":self.product.pk,"source_location":self.location.pk,
            "expected_unit":"each","quantity":"-2","reason":"Counted lower","idempotency_key":str(uuid.uuid4()),
        })
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("3.000"))

    def test_adjustment_can_set_a_physical_count_with_locked_expected_balance(self):
        self.apply("receive",changes=[(self.location,Decimal("10"))])
        self.client.force_login(self.user)
        payload={"kind":"adjust","adjustment_mode":"count","product":self.product.pk,
            "expected_unit":"each","source_location":self.location.pk,"quantity":"7","reason":"Physical recount",
            "idempotency_key":str(uuid.uuid4())}
        response=self.client.post(reverse("transaction_create"),payload)
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("7.000"))
        adjustment=StockMovement.objects.filter(product=self.product,location=self.location).latest("pk")
        self.assertEqual(adjustment.quantity_delta,Decimal("-3.000"))
        movement_count=StockMovement.objects.count()
        response=self.client.post(reverse("transaction_create"),{**payload,"quantity":"7","idempotency_key":str(uuid.uuid4())})
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockMovement.objects.count(),movement_count)

    def test_physical_count_adjustment_cannot_reduce_stock_under_reservations(self):
        from commerce.models import Party
        from commerce.services import create_order
        self.apply("receive",changes=[(self.location,Decimal("10"))])
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Count reservation")
        create_order(organization=self.organization,actor=self.user,customer=customer,location=self.location,
            lines=[(self.product.pk,"4","1.00")])
        self.client.force_login(self.user)
        response=self.client.post(reverse("transaction_create"),{
            "kind":"adjust","adjustment_mode":"count","product":self.product.pk,
            "expected_unit":"each","source_location":self.location.pk,"quantity":"3","reason":"Count below reservation",
            "idempotency_key":str(uuid.uuid4()),
        })
        self.assertEqual(response.status_code,200)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(),1)

    def test_physical_count_rechecks_observed_balance_before_writing(self):
        self.apply("receive",changes=[(self.location,Decimal("5"))])
        observed=StockBalance.objects.get(product=self.product,location=self.location).on_hand
        self.apply("receive",changes=[(self.location,Decimal("1"))])
        with self.assertRaisesMessage(StockError,"Stock changed after it was checked"):
            set_stock_count(organization=self.organization,actor=self.user,product_id=self.product.pk,
                location_id=self.location.pk,counted_quantity=Decimal("4"),expected_on_hand=observed,
                reason="Stale count",idempotency_key=uuid.uuid4())
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("6.000"))

    def test_noop_physical_count_still_rejects_a_balance_that_changed_after_observation(self):
        self.apply("receive",changes=[(self.location,Decimal("5"))])
        observed=StockBalance.objects.get(product=self.product,location=self.location).on_hand
        self.apply("issue",changes=[(self.location,Decimal("-1"))])
        with self.assertRaisesMessage(StockError,"Stock changed after this physical count was prepared"):
            set_stock_count(organization=self.organization,actor=self.user,product_id=self.product.pk,
                location_id=self.location.pk,counted_quantity=observed,expected_on_hand=observed,
                reason="Stale no-op count",idempotency_key=uuid.uuid4())

    def test_scanner_input_resolves_primary_and_alternate_codes(self):
        from catalog.models import ProductCode
        ProductCode.objects.create(organization=self.organization,product=self.product,code="ALT-FILTER",source="alternate")
        self.client.force_login(self.user)
        for code in (self.product.primary_code,"alt-filter"):
            response=self.client.post(reverse("transaction_create"),{
                "kind":"receive","scan_code":code,"source_location":self.location.pk,
                "expected_unit":"each","quantity":"1","reason":"Scanned receipt","idempotency_key":str(uuid.uuid4()),
            })
            self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("2.000"))

    def test_scanner_rejects_unknown_foreign_or_mismatched_codes(self):
        other=Organization.objects.create(name="Other scan tenant")
        other_user=User.objects.create_user(username="scanner-other",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        other_category=Category.objects.create(organization=other,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=other,actor=other_user,category=other_category,name="Foreign")
        other_product=create_product(organization=self.organization,actor=self.user,category=self.product.category,name="Other local")
        self.client.force_login(self.user)
        base={"kind":"receive","source_location":self.location.pk,"quantity":"1","expected_unit":"each","reason":"Scanner","idempotency_key":str(uuid.uuid4())}
        for code in ("UNKNOWN-001",foreign_product.primary_code):
            response=self.client.post(reverse("transaction_create"),{**base,"scan_code":code})
            self.assertEqual(response.status_code,200)
            self.assertIn("scan_code",response.context["form"].errors)
        response=self.client.post(reverse("transaction_create"),{**base,"scan_code":self.product.primary_code,"product":other_product.pk})
        self.assertEqual(response.status_code,200)
        self.assertIn("scan_code",response.context["form"].errors)
        self.assertEqual(StockTransaction.objects.count(),0)

class ReorderRuleTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="reorder-owner",password="test-pass-12345")
        self.org=Organization.objects.create(name="Reorder tenant")
        Membership.objects.create(user=self.user,organization=self.org,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=self.org,name="Parts",code_prefix="PAR")
        self.product=create_product(organization=self.org,actor=self.user,category=category,name="Filter")
        self.location=StockLocation.objects.create(organization=self.org,name="Main",code="MAIN")
        self.client.force_login(self.user)

    def create_rule(self,**overrides):
        values={"product":self.product.pk,"expected_unit":"each","location":self.location.pk,"reorder_point":"7","target_level":"12","is_enabled":"on"}
        values.update(overrides)
        return self.client.post(reverse("reorder_rule_create"),values)

    def test_reconciliation_command_is_idempotent_scoped_and_does_not_change_stock(self):
        from .models import ReorderAlert
        self.assertEqual(self.create_rule().status_code,302)
        foreign=Organization.objects.create(name="Other command tenant")
        foreign_user=User.objects.create_user(username="command-foreign-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Parts",code_prefix="OTH")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Other filter")
        foreign_location=StockLocation.objects.create(organization=foreign,name="Other",code="OTHR")
        ReorderRule.objects.create(organization=foreign,product=foreign_product,location=foreign_location,
            reorder_point=Decimal("7"),target_level=Decimal("12"))

        output=io.StringIO()
        initial_balance_count=StockBalance.objects.count()
        initial_transaction_count=StockTransaction.objects.count()
        call_command("reconcile_reorder_alerts",stdout=output)
        self.assertEqual(ReorderAlert.objects.filter(status=ReorderAlert.Status.ACTIVE).count(),2)
        self.assertEqual(ReorderAlert.objects.filter(rule__organization=self.org).count(),1)
        self.assertEqual(StockBalance.objects.count(),initial_balance_count)
        self.assertEqual(StockTransaction.objects.count(),initial_transaction_count)
        self.assertIn("2 workspace(s)",output.getvalue())

        call_command("reconcile_reorder_alerts",stdout=io.StringIO())
        self.assertEqual(ReorderAlert.objects.filter(status=ReorderAlert.Status.ACTIVE).count(),2)
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind=StockTransaction.Kind.RECEIVE,
            changes=[(self.location,Decimal("8"))],reason="Replenished",idempotency_key=uuid.uuid4())
        call_command("reconcile_reorder_alerts",stdout=io.StringIO())
        self.assertEqual(ReorderAlert.objects.filter(rule__organization=self.org,status=ReorderAlert.Status.RESOLVED).count(),1)
        self.assertEqual(ReorderAlert.objects.filter(rule__organization=foreign,status=ReorderAlert.Status.ACTIVE).count(),1)

    def test_rule_suggests_without_balance_then_tracks_reservations_and_approved_inbound(self):
        from commerce.models import Party
        from commerce.services import create_order, create_purchase_order, approve_purchase_order, receive_purchase_order
        self.assertEqual(self.create_rule().status_code,302)
        suggestion=reorder_recommendations(self.org)[0]
        self.assertEqual(suggestion["on_hand"],Decimal("0.000"))
        self.assertEqual(suggestion["suggested_quantity"],Decimal("12.000"))
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("4"))],reason="Opening",idempotency_key=uuid.uuid4())
        self.assertEqual(reorder_recommendations(self.org)[0]["suggested_quantity"],Decimal("8.000"))
        customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Buyer")
        create_order(organization=self.org,actor=self.user,customer=customer,location=self.location,lines=[(self.product.pk,"2","1.00")])
        suggestion=reorder_recommendations(self.org)[0]
        self.assertEqual(suggestion["reserved"],Decimal("2.000"))
        self.assertEqual(suggestion["suggested_quantity"],Decimal("10.000"))
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Parts supply")
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=supplier,location=self.location,lines=[(self.product.pk,"4")])
        self.assertEqual(reorder_recommendations(self.org)[0]["suggested_quantity"],Decimal("10.000"),"draft POs are not guaranteed inbound")
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        suggestion=reorder_recommendations(self.org)[0]
        self.assertEqual(suggestion["approved_inbound"],Decimal("4.000"))
        self.assertEqual(suggestion["suggested_quantity"],Decimal("6.000"))
        line=po.lines.get()
        receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=uuid.uuid4(),quantities={line.pk:"2"})
        suggestion=reorder_recommendations(self.org)[0]
        self.assertEqual(suggestion["on_hand"],Decimal("6.000"))
        self.assertEqual(suggestion["approved_inbound"],Decimal("2.000"))
        self.assertEqual(suggestion["inventory_position"],Decimal("6.000"))
        self.assertEqual(suggestion["suggested_quantity"],Decimal("6.000"))

    def test_rule_create_is_tenant_scoped_validated_and_read_only_to_staff(self):
        other=Organization.objects.create(name="Other")
        other_user=User.objects.create_user(username="other-reorder",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=other,actor=other_user,category=category,name="Private")
        invalid=self.create_rule(target_level="4")
        self.assertEqual(invalid.status_code,200)
        self.assertIn("target_level",invalid.context["form"].errors)
        cross=self.create_rule(product=foreign_product.pk)
        self.assertEqual(cross.status_code,200)
        self.assertFalse(ReorderRule.objects.exists())
        self.assertEqual(self.create_rule().status_code,302)
        Membership.objects.filter(user=self.user,organization=self.org).update(role=Membership.Role.STAFF)
        denied=self.client.post(reverse("reorder_rule_create"),{"product":self.product.pk,"location":self.location.pk,"reorder_point":"1","target_level":"2"})
        self.assertRedirects(denied,reverse("dashboard"))
        self.assertEqual(ReorderRule.objects.count(),1)
        self.assertEqual(self.client.get(reverse("reorder_list")).status_code,200)
        rule=ReorderRule.objects.get()
        self.assertEqual(self.client.get(reverse("reorder_rule_edit",args=[rule.pk])).status_code,302)
        outsider=Client(); outsider.force_login(other_user)
        self.assertEqual(outsider.get(reverse("reorder_rule_edit",args=[rule.pk])).status_code,404)

    def test_inactive_location_is_excluded_from_suggestions(self):
        self.assertEqual(self.create_rule().status_code,302)
        self.location.is_active=False; self.location.save(update_fields=("is_active",))
        self.assertEqual(reorder_recommendations(self.org),[])

    def test_disabled_or_archived_entities_do_not_generate_recommendations(self):
        self.assertEqual(self.create_rule().status_code,302)
        rule=ReorderRule.objects.get()
        rule.is_enabled=False; rule.save(update_fields=("is_enabled",))
        self.assertEqual(reorder_recommendations(self.org),[])
        rule.is_enabled=True; rule.save(update_fields=("is_enabled",))
        self.product.is_archived=True; self.product.save(update_fields=("is_archived",))
        self.assertEqual(reorder_recommendations(self.org),[])

    def test_persistent_alert_is_deduplicated_acknowledged_and_reopened_after_recovery(self):
        from .alerts import reconcile_reorder_alerts
        from commerce.models import PurchaseOrder
        self.create_rule(reorder_point="7",target_level="12")
        alerts,recommendations=reconcile_reorder_alerts(self.org)
        self.assertEqual(len(recommendations),1)
        self.assertEqual(len(alerts),1)
        first=alerts[0]
        self.assertEqual(first.status,ReorderAlert.Status.ACTIVE)
        dashboard=self.client.get(reverse("dashboard"))
        self.assertEqual(dashboard.context["active_reorder_alerts"][0].pk,first.pk)
        self.assertEqual(reconcile_reorder_alerts(self.org)[0][0].pk,first.pk)
        self.assertEqual(ReorderAlert.objects.count(),1)
        response=self.client.post(reverse("reorder_alert_acknowledge",args=(first.pk,)))
        self.assertEqual(response.status_code,302)
        first.refresh_from_db()
        self.assertEqual(first.status,ReorderAlert.Status.ACKNOWLEDGED)
        self.assertEqual(first.acknowledged_by_id,self.user.pk)
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("8"))],reason="Replenished",idempotency_key=uuid.uuid4())
        self.assertEqual(reconcile_reorder_alerts(self.org)[0],[])
        first.refresh_from_db()
        self.assertEqual(first.status,ReorderAlert.Status.RESOLVED)
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="issue",changes=[(self.location,Decimal("-2"))],reason="Stock used",idempotency_key=uuid.uuid4())
        current,recommendations=reconcile_reorder_alerts(self.org)
        self.assertEqual(len(current),1)
        self.assertNotEqual(current[0].pk,first.pk)
        self.assertEqual(current[0].status,ReorderAlert.Status.ACTIVE)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org).count(),0)

    def test_alert_acknowledgement_is_tenant_and_role_scoped(self):
        from .alerts import acknowledge_reorder_alert, reconcile_reorder_alerts
        self.create_rule()
        alert=reconcile_reorder_alerts(self.org)[0][0]
        other=Organization.objects.create(name="Other alert tenant")
        with self.assertRaises(StockError):
            acknowledge_reorder_alert(organization=other,actor=self.user,alert_id=alert.pk)
        Membership.objects.filter(user=self.user,organization=self.org).update(role=Membership.Role.READ_ONLY)
        with self.assertRaises(StockError):
            acknowledge_reorder_alert(organization=self.org,actor=self.user,alert_id=alert.pk)
        response=self.client.get(reverse("reorder_list"))
        self.assertNotContains(response,"Acknowledge")
        self.assertContains(response,"Needs attention")
        alert.refresh_from_db()
        self.assertEqual(alert.status,ReorderAlert.Status.ACTIVE)

class StocktakeTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="count-manager",password="test-pass-12345")
        self.org=Organization.objects.create(name="Count tenant")
        Membership.objects.create(user=self.user,organization=self.org,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=self.org,name="Parts",code_prefix="PAR")
        self.product=create_product(organization=self.org,actor=self.user,category=category,name="Filter")
        self.location=StockLocation.objects.create(organization=self.org,name="Main",code="MAIN")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("10"))],reason="Opening",idempotency_key=uuid.uuid4())

    def worksheet(self,stocktake,*rows):
        output=io.StringIO(newline="")
        writer=csv.writer(output); writer.writerow(WORKSHEET_COLUMNS)
        writer.writerows(rows)
        return output.getvalue().encode()

    def test_multi_location_cycle_captures_each_site_and_tracks_independent_posting(self):
        branch=StockLocation.objects.create(organization=self.org,name="Branch",code="BRANCH")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(branch,Decimal("4"))],reason="Branch opening",idempotency_key=uuid.uuid4())
        self.client.force_login(self.user)
        response=self.client.post(reverse("stocktake_cycle_create"),{"name":"Quarterly warehouse count","locations":[str(branch.pk),str(self.location.pk)]})
        self.assertEqual(response.status_code,302)
        cycle=StocktakeCycle.objects.get(organization=self.org)
        self.assertRedirects(response,reverse("stocktake_cycle_detail",args=(cycle.pk,)))
        children=list(cycle.stocktakes.select_related("location").order_by("location_id"))
        self.assertEqual(len(children),2)
        expected={item.location_id:item.lines.get(product=self.product).expected_quantity for item in children}
        self.assertEqual(expected,{self.location.pk:Decimal("10.000"),branch.pk:Decimal("4.000")})
        self.assertContains(self.client.get(reverse("stocktake_cycle_detail",args=(cycle.pk,))),"0 / 1")
        for stocktake in children:
            line=stocktake.lines.get(product=self.product)
            record_stocktake_count(organization=self.org,actor=self.user,line_id=line.pk,raw_quantity=line.expected_quantity)
        posted=post_stocktake(organization=self.org,actor=self.user,stocktake_id=children[0].pk)
        self.assertEqual(posted.status,Stocktake.Status.POSTED)
        children[1].refresh_from_db()
        self.assertEqual(children[1].status,Stocktake.Status.OPEN)
        response=self.client.get(reverse("stocktake_cycle_detail",args=(cycle.pk,)))
        self.assertContains(response,"Posted")
        self.assertEqual(response.context["summary"]["posted"],1)
        self.assertEqual(response.context["summary"]["open"],1)
        self.assertEqual(response.context["summary"]["fully_counted"],2)
        branch_take=next(item for item in children if item.location_id==branch.pk)
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(branch,Decimal("1"))],reason="Late branch receipt",idempotency_key=uuid.uuid4())
        fresh=restart_stocktake(organization=self.org,actor=self.user,stocktake_id=branch_take.pk)
        self.assertEqual(fresh.cycle_id,cycle.pk)
        response=self.client.get(reverse("stocktake_cycle_detail",args=(cycle.pk,)))
        self.assertEqual(len(response.context["stocktakes"]),2)
        self.assertIn(fresh.pk,[item.pk for item in response.context["stocktakes"]])
        self.assertNotIn(branch_take.pk,[item.pk for item in response.context["stocktakes"]])
        self.assertEqual(response.context["summary"]["fully_counted"],1)
        cancel_stocktake(organization=self.org,actor=self.user,stocktake_id=fresh.pk)
        response=self.client.get(reverse("stocktake_cycle_detail",args=(cycle.pk,)))
        self.assertContains(response,"Start replacement count")
        response=self.client.post(reverse("stocktake_cycle_replace",args=(fresh.pk,)))
        self.assertRedirects(response,reverse("stocktake_cycle_detail",args=(cycle.pk,)))
        latest=cycle.stocktakes.filter(location=branch).order_by("-created_at","-pk").first()
        self.assertNotEqual(latest.pk,fresh.pk)
        self.assertEqual(latest.status,Stocktake.Status.OPEN)
        self.assertEqual(latest.lines.get(product=self.product).expected_quantity,Decimal("5.000"))
        foreign=Organization.objects.create(name="Other cycle tenant")
        self.assertEqual(self.client.get(reverse("stocktake_cycle_detail",args=(StocktakeCycle.objects.create(organization=foreign,name="Foreign cycle",created_by=self.user).pk,))).status_code,404)

    def test_multi_location_cycle_rejects_single_location_and_foreign_locations_atomically(self):
        from .stocktakes import StockError as StocktakeError
        with self.assertRaisesMessage(StocktakeError,"between 2 and 20"):
            create_stocktake_cycle(organization=self.org,actor=self.user,name="One site",location_ids=[self.location.pk])
        other=Organization.objects.create(name="Foreign cycle location")
        foreign=StockLocation.objects.create(organization=other,name="Private",code="PRIVATE")
        with self.assertRaisesMessage(StocktakeError,"active locations"):
            create_stocktake_cycle(organization=self.org,actor=self.user,name="Invalid selection",location_ids=[self.location.pk,foreign.pk])
        self.assertFalse(StocktakeCycle.objects.filter(organization=self.org).exists())

    def test_cycle_csv_export_streams_latest_tenant_scoped_counts_formula_safe(self):
        branch=StockLocation.objects.create(organization=self.org,name="@branch",code="BRANCH")
        Product.objects.filter(pk=self.product.pk).update(name="=2+2")
        cycle,children=create_stocktake_cycle(organization=self.org,actor=self.user,
            name="Count export",location_ids=[self.location.pk,branch.pk])
        line=children[0].lines.get(product=self.product)
        record_stocktake_count(organization=self.org,actor=self.user,line_id=line.pk,raw_quantity=Decimal("8"))
        foreign=Organization.objects.create(name="Foreign line product")
        foreign_user=User.objects.create_user(username="foreign-line-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Private",code_prefix="PRV")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="PRIVATE-PRODUCT-SECRET")
        StocktakeLine.objects.create(stocktake=children[0],product=foreign_product,expected_quantity=Decimal("99"))
        foreign_location=StockLocation.objects.create(organization=foreign,name="PRIVATE-LOCATION-SECRET",code="PRIV")
        malformed=Stocktake.objects.create(organization=self.org,cycle=cycle,location=foreign_location,created_by=self.user)
        StocktakeLine.objects.create(stocktake=malformed,product=self.product,expected_quantity=Decimal("10"))
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",
            changes=[(self.location,Decimal("1"))],reason="Movement after count",idempotency_key=uuid.uuid4())
        self.client.force_login(self.user)

        response=self.client.get(reverse("stocktake_cycle_export",args=(cycle.pk,)))
        content=b"".join(response.streaming_content).decode("utf-8")
        rows=list(csv.reader(io.StringIO(content)))

        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        self.assertEqual(response["X-Content-Type-Options"],"nosniff")
        self.assertIn("attachment",response["Content-Disposition"])
        self.assertEqual(rows[0][-4:], ["expected_quantity","counted_quantity","variance","stale_open_attempt"])
        exported=next(row for row in rows[1:] if row[6]==self.product.primary_code and row[2]=="MAIN")
        self.assertEqual(exported[3],"Main")
        self.assertEqual(exported[8],"each")
        self.assertEqual(exported[9],"10.000")
        self.assertEqual(exported[10],"8.000")
        self.assertEqual(exported[11],"-2.000")
        self.assertEqual(exported[12],"true")
        branch_row=next(row for row in rows[1:] if row[3]=="'@branch")
        self.assertEqual(branch_row[7],"'=2+2")
        self.assertEqual(branch_row[12],"false")
        self.assertNotIn("PRIVATE-PRODUCT-SECRET",content)
        self.assertNotIn("PRIVATE-LOCATION-SECRET",content)

        foreign_cycle=StocktakeCycle.objects.create(organization=foreign,name="Private cycle",created_by=foreign_user)
        self.assertEqual(self.client.get(reverse("stocktake_cycle_export",args=(foreign_cycle.pk,))).status_code,404)

    def test_stocktake_worksheet_export_and_csv_import_save_partial_counts_without_posting(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        self.client.force_login(self.user)
        exported=self.client.get(reverse("stocktake_worksheet_export",args=(stocktake.pk,)))
        self.assertEqual(exported.status_code,200)
        self.assertEqual(exported["Cache-Control"],"private, no-store")
        self.assertIn("attachment",exported["Content-Disposition"])
        rows=list(csv.reader(io.StringIO(exported.content.decode())))
        self.assertEqual(rows[0],list(WORKSHEET_COLUMNS))
        rows[1][-1]="8.5"
        completed=io.StringIO(newline=""); csv.writer(completed).writerows(rows)
        upload=SimpleUploadedFile("count.csv",completed.getvalue().encode(),content_type="text/csv")
        response=self.client.post(reverse("stocktake_detail",args=(stocktake.pk,)),{"action":"import_worksheet","worksheet":upload})
        self.assertRedirects(response,reverse("stocktake_detail",args=(stocktake.pk,)))
        self.assertEqual(stocktake.lines.get(product=self.product).counted_quantity,Decimal("8.500"))
        self.assertEqual(StockMovement.objects.filter(organization=self.org).count(),1)

    def test_stocktake_worksheet_import_supports_more_than_500_products_with_a_bounded_limit(self):
        products=Product.objects.bulk_create([
            Product(organization=self.org,category=self.product.category,name=f"Bulk item {index:04d}",created_by=self.user)
            for index in range(501)
        ])
        ProductCode.objects.bulk_create([
            ProductCode(organization=self.org,product=product,code=f"BULK{index:04d}",is_primary=True,source="test")
            for index,product in enumerate(products)
        ])
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        rows=[(str(stocktake.pk),f"BULK{index:04d}",product.name,"each","0.000","","1") for index,product in enumerate(products)]
        record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,*rows))
        self.assertEqual(stocktake.lines.filter(counted_quantity=Decimal("1.000")).count(),501)
        too_many=rows*10+[rows[0]]
        with self.assertRaisesMessage(StockError,"at most 5000 counted rows"):
            record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,*too_many))
        self.assertEqual(stocktake.lines.filter(counted_quantity=Decimal("1.000")).count(),501)

    def test_stocktake_worksheet_export_neutralizes_formula_text_and_is_tenant_scoped(self):
        product=create_product(organization=self.org,actor=self.user,category=self.product.category,name="=1+1",existing_code="FORMULA1")
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        self.client.force_login(self.user)
        response=self.client.get(reverse("stocktake_worksheet_export",args=(stocktake.pk,)))
        rows=list(csv.reader(io.StringIO(response.content.decode())))
        matching=[row for row in rows[1:] if row[1]=="FORMULA1"]
        self.assertEqual(matching[0][2],"'=1+1")
        other=Organization.objects.create(name="Private stocktake")
        other_user=User.objects.create_user(username="private-stocktake",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        foreign_location=StockLocation.objects.create(organization=other,name="Private",code="PRIVATE")
        foreign=create_stocktake(organization=other,actor=other_user,location_id=foreign_location.pk)
        self.assertEqual(self.client.get(reverse("stocktake_worksheet_export",args=(foreign.pk,))).status_code,404)

    def test_stocktake_worksheet_rejects_newer_saved_count_but_accepts_an_edit_of_current_baseline(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        downloaded=list(csv.reader(io.StringIO(stocktake_worksheet_csv(organization=self.org,stocktake=stocktake))))
        downloaded[1][-1]="8"
        stale_file=io.StringIO(newline=""); csv.writer(stale_file).writerows(downloaded)
        record_stocktake_count(organization=self.org,actor=self.user,line_id=stocktake.lines.get(product=self.product).pk,raw_quantity="7")
        with self.assertRaisesMessage(StockError,"older saved count"):
            record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=stale_file.getvalue().encode())
        current=list(csv.reader(io.StringIO(stocktake_worksheet_csv(organization=self.org,stocktake=stocktake))))
        self.assertEqual(current[1][-2],"7.000")
        current[1][-1]="8"
        fresh_file=io.StringIO(newline=""); csv.writer(fresh_file).writerows(current)
        record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=fresh_file.getvalue().encode())
        self.assertEqual(stocktake.lines.get(product=self.product).counted_quantity,Decimal("8"))

    def test_stocktake_worksheet_rejects_duplicate_unknown_unlisted_and_bad_rows_atomically(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        other=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Added later",existing_code="LATER1")
        valid=(str(stocktake.pk),self.product.primary_code,self.product.name,self.product.unit,"10.000","","5")
        duplicate=(str(stocktake.pk),self.product.primary_code,self.product.name,self.product.unit,"10.000","","6")
        ProductCode.objects.create(organization=self.org,product=self.product,code="ALT-FILTER",is_primary=False)
        duplicate_alias=(str(stocktake.pk),"ALT-FILTER",self.product.name,self.product.unit,"10.000","","7")
        unknown=(str(stocktake.pk),"UNKNOWN1","Unknown","each","0","","3")
        unlisted=(str(stocktake.pk),other.primary_code,other.name,other.unit,"0","","4")
        bad_count=(str(stocktake.pk),self.product.primary_code,self.product.name,self.product.unit,"10.000","","1.0000")
        for rows in ((valid,duplicate),(valid,duplicate_alias),(valid,unknown),(valid,unlisted),(valid,bad_count)):
            with self.assertRaises(StockError,msg=repr(rows)):
                record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,*rows))
            self.assertIsNone(stocktake.lines.get(product=self.product).counted_quantity)

    def test_stocktake_worksheet_rejects_other_stocktake_or_stale_snapshot(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        row=(str(stocktake.pk+1),self.product.primary_code,self.product.name,self.product.unit,"10.000","","9")
        with self.assertRaisesMessage(StockError,"different stocktake"):
            record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,row))
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("1"))],reason="Receipt during count",idempotency_key=uuid.uuid4())
        row=(str(stocktake.pk),self.product.primary_code,self.product.name,self.product.unit,"10.000","","9")
        with self.assertRaisesMessage(StockError,"Stock changed"):
            record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,row))
        self.assertIsNone(stocktake.lines.get(product=self.product).counted_quantity)

    def test_stocktake_worksheet_requires_stock_role_and_open_count(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        row=(str(stocktake.pk),self.product.primary_code,self.product.name,self.product.unit,"10.000","","9")
        Membership.objects.filter(organization=self.org,user=self.user).update(role=Membership.Role.READ_ONLY)
        with self.assertRaises(StockError):
            record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,row))
        Membership.objects.filter(organization=self.org,user=self.user).update(role=Membership.Role.OWNER)
        cancel_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)
        with self.assertRaisesMessage(StockError,"Only open stocktakes"):
            record_stocktake_csv_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,content=self.worksheet(stocktake,row))

    def test_variance_posts_once_to_audited_ledger_and_zero_variance_has_no_movement(self):
        create_product(organization=self.org,actor=self.user,category=self.product.category,name="Unstocked part")
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        lines=list(stocktake.lines.order_by("product_id"))
        record_stocktake_count(organization=self.org,actor=self.user,line_id=lines[0].pk,raw_quantity="7")
        record_stocktake_count(organization=self.org,actor=self.user,line_id=lines[1].pk,raw_quantity="0")
        posted=post_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)
        self.assertEqual(posted.status,"posted")
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("7.000"))
        variance=StockTransaction.objects.filter(reason=f"Stocktake #{stocktake.pk} variance").get()
        self.assertEqual(variance.kind,"adjust")
        self.assertEqual(list(variance.movements.values_list("quantity_delta",flat=True)),[Decimal("-3.000")])
        self.assertEqual(StockTransaction.objects.count(),2) # opening receipt plus one non-zero variance
        self.assertEqual(StocktakeLine.objects.get(pk=lines[0].pk).counted_quantity,Decimal("7.000"))
        with self.assertRaises(StockError):
            post_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)

    def test_incomplete_or_stale_stocktake_cannot_post(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        line=stocktake.lines.get()
        with self.assertRaises(StockError):
            post_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)
        record_stocktake_count(organization=self.org,actor=self.user,line_id=line.pk,raw_quantity="10")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("1"))],reason="Receipt during count",idempotency_key=uuid.uuid4())
        with self.assertRaisesMessage(StockError,"Stock moved"):
            post_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)
        self.assertEqual(stocktake.status,"open")
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("11.000"))

    def test_restart_cancels_stale_attempt_and_snapshots_current_stock(self):
        old=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        old_line=old.lines.get()
        record_stocktake_count(organization=self.org,actor=self.user,line_id=old_line.pk,raw_quantity="10")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("2"))],reason="Receipt during count",idempotency_key=uuid.uuid4())
        current=restart_stocktake(organization=self.org,actor=self.user,stocktake_id=old.pk)
        old.refresh_from_db()
        self.assertEqual(old.status,Stocktake.Status.CANCELLED)
        self.assertNotEqual(current.pk,old.pk)
        self.assertEqual(current.location_id,self.location.pk)
        self.assertEqual(current.lines.get(product=self.product).expected_quantity,Decimal("12.000"))
        self.assertGreater(current.lines.get(product=self.product).movement_watermark,old_line.movement_watermark)
        self.assertIsNone(current.lines.get(product=self.product).counted_quantity)
        with self.assertRaisesMessage(StockError,"Only open stocktakes"):
            post_stocktake(organization=self.org,actor=self.user,stocktake_id=old.pk)

    def test_stale_stocktake_ui_offers_guided_restart(self):
        self.client.force_login(self.user)
        old=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("1"))],reason="Receipt during count",idempotency_key=uuid.uuid4())
        url=reverse("stocktake_detail",args=[old.pk])
        response=self.client.get(url)
        self.assertTrue(response.context["stale"])
        self.assertContains(response,"Restart with current stock")
        response=self.client.post(url,{"action":"restart"})
        self.assertEqual(response.status_code,302)
        old.refresh_from_db()
        self.assertEqual(old.status,Stocktake.Status.CANCELLED)
        new=Stocktake.objects.exclude(pk=old.pk).get()
        self.assertEqual(new.lines.get(product=self.product).expected_quantity,Decimal("11.000"))

    def test_staff_sees_stale_warning_and_can_restart_count(self):
        self.client.force_login(self.user)
        old=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        Membership.objects.filter(user=self.user,organization=self.org).update(role=Membership.Role.STAFF)
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("1"))],reason="Receipt during count",idempotency_key=uuid.uuid4())
        response=self.client.get(reverse("stocktake_detail",args=[old.pk]))
        self.assertTrue(response.context["stale"])
        self.assertContains(response,"Restart with current stock")

    def test_stocktake_scan_lookup_jumps_to_tenant_product_count(self):
        self.client.force_login(self.user)
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        line=stocktake.lines.get(product=self.product)
        ProductCode.objects.create(organization=self.org,product=self.product,code="ALT-FILTER",is_primary=False)
        url=reverse("stocktake_detail",args=[stocktake.pk])
        for code in (self.product.primary_code," alt-filter "):
            response=self.client.post(url,{"action":"scan_lookup","scan_code":code})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.context["focus_line_id"],line.pk)
            self.assertContains(response,f'id="count-{line.pk}"')
        self.assertIsNone(line.counted_quantity)

    def test_stocktake_scan_lookup_rejects_foreign_and_unlisted_products(self):
        self.client.force_login(self.user)
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        other=Organization.objects.create(name="Foreign scan tenant")
        other_user=User.objects.create_user(username="foreign-scan-owner",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=other,name="Parts",code_prefix="FOR")
        foreign_product=create_product(organization=other,actor=other_user,category=foreign_category,name="Foreign item")
        url=reverse("stocktake_detail",args=[stocktake.pk])
        response=self.client.post(url,{"action":"scan_lookup","scan_code":foreign_product.primary_code})
        self.assertContains(response,"No active product has that code in this workspace.")
        unlisted=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Added after count")
        response=self.client.post(url,{"action":"scan_lookup","scan_code":unlisted.primary_code})
        self.assertContains(response,"This product is not part of the current stocktake.")

    def test_stocktake_is_tenant_scoped_and_staff_cannot_post(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        other=Organization.objects.create(name="Other count tenant")
        with self.assertRaises(StockError):
            post_stocktake(organization=other,actor=self.user,stocktake_id=stocktake.pk)
        line=stocktake.lines.get()
        record_stocktake_count(organization=self.org,actor=self.user,line_id=line.pk,raw_quantity="10")
        Membership.objects.filter(user=self.user,organization=self.org).update(role=Membership.Role.STAFF)
        with self.assertRaisesMessage(StockError,"manager"):
            post_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)

    def test_count_rejects_invalid_values_and_read_only_member(self):
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        line=stocktake.lines.get()
        for value in ("-1","1.0001","NaN","1000000000000000"):
            with self.assertRaises(StockError):
                record_stocktake_count(organization=self.org,actor=self.user,line_id=line.pk,raw_quantity=value)
        Membership.objects.filter(user=self.user,organization=self.org).update(role=Membership.Role.READ_ONLY)
        with self.assertRaises(StockError):
            record_stocktake_count(organization=self.org,actor=self.user,line_id=line.pk,raw_quantity="10")
        self.assertIsNone(stocktake.lines.get().counted_quantity)

    def test_bulk_count_saves_partial_work_atomically_and_scopes_lines(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second")
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        lines={line.product_id:line for line in stocktake.lines.all()}
        saved=record_stocktake_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,raw_counts={str(lines[self.product.pk].pk):"9"})
        self.assertEqual(saved,1)
        self.assertEqual(StocktakeLine.objects.get(pk=lines[self.product.pk].pk).counted_quantity,Decimal("9.000"))
        self.assertIsNone(StocktakeLine.objects.get(pk=lines[second.pk].pk).counted_quantity)
        foreign=Organization.objects.create(name="Foreign")
        foreign_line=StocktakeLine.objects.create(stocktake=Stocktake.objects.create(organization=foreign,location=StockLocation.objects.create(organization=foreign,name="Foreign",code="FOREIGN"),created_by=self.user),product=self.product,expected_quantity=0)
        with self.assertRaises(StockError):
            record_stocktake_counts(organization=self.org,actor=self.user,stocktake_id=stocktake.pk,raw_counts={str(lines[second.pk].pk):"8",str(foreign_line.pk):"3"})
        self.assertIsNone(StocktakeLine.objects.get(pk=lines[second.pk].pk).counted_quantity)

    def test_ui_create_count_and_post_workflow(self):
        self.client.force_login(self.user)
        response=self.client.post(reverse("stocktake_create"),{"location":self.location.pk})
        self.assertEqual(response.status_code,302)
        stocktake=Stocktake.objects.get()
        line=stocktake.lines.get()
        response=self.client.post(reverse("stocktake_detail",args=[stocktake.pk]),{"action":"save_counts",f"count_{line.pk}":"8"})
        self.assertEqual(response.status_code,302)
        response=self.client.post(reverse("stocktake_detail",args=[stocktake.pk]),{"action":"post"})
        self.assertEqual(response.status_code,302)
        self.assertEqual(Stocktake.objects.get().status,"posted")
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("8.000"))
        self.assertEqual(self.client.get(reverse("stocktake_detail",args=[stocktake.pk])).status_code,200)

    def test_malformed_line_ids_are_handled_without_server_error(self):
        self.client.force_login(self.user)
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        for malformed in (None,"abc","-1","999999999999999999999999999999"):
            payload={"action":"count","counted_quantity":"5"}
            if malformed is not None:
                payload["line_id"]=malformed
            response=self.client.post(reverse("stocktake_detail",args=[stocktake.pk]),payload)
            self.assertEqual(response.status_code,302)
        self.assertIsNone(stocktake.lines.get().counted_quantity)

    def test_stocktake_post_is_atomic_when_variance_would_break_reservation(self):
        from commerce.models import Party
        from commerce.services import create_order
        customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Buyer")
        create_order(organization=self.org,actor=self.user,customer=customer,location=self.location,lines=[(self.product.pk,"6","1.00")])
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",changes=[(self.location,Decimal("2"))],reason="Opening",idempotency_key=uuid.uuid4())
        stocktake=create_stocktake(organization=self.org,actor=self.user,location_id=self.location.pk)
        lines={line.product_id:line for line in stocktake.lines.all()}
        record_stocktake_count(organization=self.org,actor=self.user,line_id=lines[self.product.pk].pk,raw_quantity="5")
        record_stocktake_count(organization=self.org,actor=self.user,line_id=lines[second.pk].pk,raw_quantity="3")
        before=StockTransaction.objects.count()
        with self.assertRaises(InsufficientStock):
            post_stocktake(organization=self.org,actor=self.user,stocktake_id=stocktake.pk)
        self.assertEqual(Stocktake.objects.get(pk=stocktake.pk).status,"open")
        self.assertEqual(StockTransaction.objects.count(),before)
        self.assertEqual(StockBalance.objects.get(product=second,location=self.location).on_hand,Decimal("2.000"))

@skipUnlessDBFeature("has_select_for_update")
class InventoryConcurrencyTests(TransactionTestCase):
    reset_sequences = True
    def setUp(self):
        self.user = User.objects.create_user(username="concurrent", password="test-pass-12345")
        self.organization = Organization.objects.create(name="Concurrent")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        category = Category.objects.create(organization=self.organization, name="Parts", code_prefix="PAR")
        self.product = create_product(organization=self.organization, actor=self.user, category=category, name="Oil Filter")
        self.location = StockLocation.objects.create(organization=self.organization, name="Main", code="MAIN")
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=self.product.pk, kind="receive", changes=[(self.location, Decimal("5"))], reason="Opening", idempotency_key=uuid.uuid4())

    def _wait_for_lock_wait(self, backend_pid, timeout=8):
        deadline=monotonic()+timeout
        while monotonic()<deadline:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s",[backend_pid])
                row=cursor.fetchone()
            if row and row[0]=="Lock":
                return True
            sleep(0.01)
        return False

    def _start_unit_edit(self, product, started, connection_ready, backend_pid, errors):
        started.set()
        try:
            connection=connections["default"]
            connection.ensure_connection()
            backend_pid.append(connection.connection.info.backend_pid)
            connection_ready.set()
            update_product(organization=self.organization,actor=self.user,product=Product.objects.get(pk=product.pk),
                category=product.category,name=product.name,unit="box")
            return "changed"
        except ValueError as error:
            return "rejected" if "quantity history" in str(error) else "error"
        except BaseException as error:
            errors.append(repr(error))
            raise
        finally:
            connection_ready.set()
            connections.close_all()

    def test_first_stock_write_serializes_before_unit_history_check(self):
        from inventory.models import StockMovement
        product=create_product(organization=self.organization,actor=self.user,category=self.product.category,name="First receipt unit")
        movement_waiting=Event(); allow_movement=Event(); edit_started=Event(); edit_ready=Event(); edit_pid=[]; edit_errors=[]
        original_create=StockMovement.objects.create
        def pause_movement(*args,**kwargs):
            movement_waiting.set()
            if not allow_movement.wait(8):
                raise TimeoutError("Test did not release the paused stock movement.")
            return original_create(*args,**kwargs)
        def receive_first_stock():
            try:
                with patch("inventory.services.StockMovement.objects.create",side_effect=pause_movement):
                    apply_stock_transaction(organization=self.organization,actor=self.user,product_id=product.pk,kind="receive",
                        changes=[(self.location,Decimal("2"))],reason="First receipt",idempotency_key=uuid.uuid4())
                return True
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            writer=pool.submit(receive_first_stock)
            self.assertTrue(movement_waiting.wait(15))
            editor=pool.submit(self._start_unit_edit,product,edit_started,edit_ready,edit_pid,edit_errors)
            self.assertTrue(edit_started.wait(15))
            try:
                self.assertTrue(edit_ready.wait(15),str(edit_errors))
                self.assertTrue(self._wait_for_lock_wait(edit_pid[0]),"Unit edit did not wait for the product row held by the first stock write.")
            finally:
                allow_movement.set()
            self.assertTrue(writer.result(timeout=10))
            self.assertEqual(editor.result(timeout=10),"rejected")
        self.assertEqual(Product.objects.get(pk=product.pk).unit,"each")

    def test_first_reorder_rule_write_serializes_before_unit_history_check(self):
        from .models import ReorderRule
        product=create_product(organization=self.organization,actor=self.user,category=self.product.category,name="First rule unit")
        rule_waiting=Event(); allow_rule=Event(); edit_started=Event(); edit_ready=Event(); edit_pid=[]; edit_errors=[]
        original_lock=lock_products_for_quantity_history
        def pause_after_product_lock(**kwargs):
            result=original_lock(**kwargs)
            rule_waiting.set()
            if not allow_rule.wait(8):
                raise TimeoutError("Test did not release the paused reorder rule.")
            return result
        def create_first_rule():
            try:
                with patch("catalog.services.lock_products_for_quantity_history",side_effect=pause_after_product_lock):
                    return ReorderRule.objects.create(organization=self.organization,product=product,location=self.location,
                        reorder_point=1,target_level=3)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            writer=pool.submit(create_first_rule)
            self.assertTrue(rule_waiting.wait(15))
            editor=pool.submit(self._start_unit_edit,product,edit_started,edit_ready,edit_pid,edit_errors)
            self.assertTrue(edit_started.wait(15))
            try:
                self.assertTrue(edit_ready.wait(15),str(edit_errors))
                self.assertTrue(self._wait_for_lock_wait(edit_pid[0]),"Unit edit did not wait for the product row held by the first reorder rule write.")
            finally:
                allow_rule.set()
            writer.result(timeout=10)
            self.assertEqual(editor.result(timeout=10),"rejected")
        self.assertEqual(Product.objects.get(pk=product.pk).unit,"each")

    def test_cycle_replacement_does_not_deadlock_with_restart_child_insert(self):
        from .stocktakes import create_stocktake_cycle, restart_stocktake, replace_cancelled_cycle_location
        cycle,children=create_stocktake_cycle(organization=self.organization,actor=self.user,name="Restart/replacement race",location_ids=[
            self.location.pk,StockLocation.objects.create(organization=self.organization,name="Branch",code="BRANCH").pk,
        ])
        cancelled=restart_stocktake(organization=self.organization,actor=self.user,stocktake_id=children[0].pk)
        # The first child is now cancelled and the returned child is open.
        current=Stocktake.objects.get(pk=cancelled.pk)
        creation_waiting=Event(); allow_creation=Event(); replacement_started=Event(); replacement_ready=Event(); replacement_pid=[]; replacement_errors=[]
        original_create=Stocktake.objects.create
        def pause_child_insert(*args,**kwargs):
            creation_waiting.set()
            if not allow_creation.wait(8):
                raise TimeoutError("Test did not release the paused stocktake child insert.")
            return original_create(*args,**kwargs)
        def restart_current():
            try:
                with patch("inventory.stocktakes.Stocktake.objects.create",side_effect=pause_child_insert):
                    return restart_stocktake(organization=self.organization,actor=self.user,stocktake_id=current.pk).pk
            finally:
                connections.close_all()
        def replace_old_attempt():
            replacement_started.set()
            try:
                connection=connections["default"]
                connection.ensure_connection()
                replacement_pid.append(connection.connection.info.backend_pid)
                replacement_ready.set()
                replace_cancelled_cycle_location(organization=self.organization,actor=self.user,stocktake_id=children[0].pk)
                return "unexpectedly replaced"
            except StockError:
                return "rejected"
            except BaseException as error:
                replacement_errors.append(repr(error))
                raise
            finally:
                replacement_ready.set()
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            restarting=pool.submit(restart_current)
            self.assertTrue(creation_waiting.wait(15))
            replacing=pool.submit(replace_old_attempt)
            self.assertTrue(replacement_started.wait(15))
            try:
                self.assertTrue(replacement_ready.wait(15),str(replacement_errors))
                self.assertTrue(self._wait_for_lock_wait(replacement_pid[0]),"Replacement did not wait for the active child row.")
            finally:
                allow_creation.set()
            restarting.result(timeout=10)
            self.assertEqual(replacing.result(timeout=10),"rejected")
        attempts=Stocktake.objects.filter(cycle=cycle,location=children[0].location)
        self.assertEqual(attempts.count(),3)
        latest=attempts.order_by("-created_at","-pk").first()
        self.assertEqual(latest.status,Stocktake.Status.OPEN)
        self.assertEqual(attempts.filter(status=Stocktake.Status.OPEN).count(),1)

    def test_concurrent_issues_cannot_oversell(self):
        barrier = Barrier(2)
        def issue():
            try:
                barrier.wait(timeout=10)
                apply_stock_transaction(organization=self.organization, actor=self.user, product_id=self.product.pk, kind="issue", changes=[(self.location, Decimal("-4"))], reason="Concurrent issue", idempotency_key=uuid.uuid4())
                return True
            except InsufficientStock:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: issue(), range(2)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(StockBalance.objects.get(product=self.product, location=self.location).on_hand, Decimal("1.000"))
        self.assertEqual(sum(StockMovement.objects.filter(product=self.product).values_list("quantity_delta", flat=True)), Decimal("1.000"))

    def test_multi_location_cycle_and_transfer_capture_one_consistent_balance_boundary(self):
        from .stocktakes import create_stocktake_cycle
        branch=StockLocation.objects.create(organization=self.organization,name="Branch",code="BRANCH")
        barrier=Barrier(2)
        def start_cycle():
            try:
                barrier.wait(timeout=10)
                cycle,_=create_stocktake_cycle(organization=self.organization,actor=self.user,name="Concurrent round",location_ids=[self.location.pk,branch.pk])
                return cycle.pk
            finally:
                connections.close_all()
        def transfer():
            try:
                barrier.wait(timeout=10)
                apply_stock_transaction(organization=self.organization,actor=self.user,product_id=self.product.pk,kind="transfer",
                    changes=[(self.location,Decimal("-2")),(branch,Decimal("2"))],reason="Transfer during cycle start",idempotency_key=uuid.uuid4())
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            cycle_future=pool.submit(start_cycle)
            transfer_future=pool.submit(transfer)
            cycle_id=cycle_future.result()
            transfer_future.result()
        takes=Stocktake.objects.filter(cycle_id=cycle_id).select_related("location")
        captured={take.location_id:take.lines.get(product=self.product).expected_quantity for take in takes}
        self.assertIn(captured,(
            {self.location.pk:Decimal("5.000"),branch.pk:Decimal("0.000")},
            {self.location.pk:Decimal("3.000"),branch.pk:Decimal("2.000")},
        ))

    def test_cycle_snapshot_and_stock_writer_serialize_before_balance_capture(self):
        from .stocktakes import create_stocktake_cycle
        branch=StockLocation.objects.create(organization=self.organization,name="Snapshot branch",code="SNAPBR")
        product_locked=Event(); allow_snapshot=Event(); writer_started=Event(); writer_ready=Event(); writer_pid=[]; errors=[]
        original_lock=lock_products_for_quantity_history
        def pause_after_snapshot_product_locks(**kwargs):
            result=original_lock(**kwargs)
            product_locked.set()
            if not allow_snapshot.wait(8):
                raise TimeoutError("Test did not release the paused stocktake snapshot.")
            return result
        def capture_cycle():
            try:
                with patch("inventory.stocktakes.lock_products_for_quantity_history",side_effect=pause_after_snapshot_product_locks):
                    cycle,_=create_stocktake_cycle(organization=self.organization,actor=self.user,name="Snapshot/write boundary",
                        location_ids=[self.location.pk,branch.pk])
                    return cycle.pk
            finally:
                connections.close_all()
        def receive_during_snapshot():
            writer_started.set()
            try:
                connection=connections["default"]
                connection.ensure_connection()
                writer_pid.append(connection.connection.info.backend_pid)
                writer_ready.set()
                apply_stock_transaction(organization=self.organization,actor=self.user,product_id=self.product.pk,kind="receive",
                    changes=[(self.location,Decimal("2"))],reason="Receipt concurrent with cycle",idempotency_key=uuid.uuid4())
                return True
            except BaseException as error:
                errors.append(repr(error))
                raise
            finally:
                writer_ready.set()
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            cycle_future=pool.submit(capture_cycle)
            self.assertTrue(product_locked.wait(15))
            writer_future=pool.submit(receive_during_snapshot)
            self.assertTrue(writer_started.wait(15))
            try:
                self.assertTrue(writer_ready.wait(15),str(errors))
                self.assertTrue(self._wait_for_lock_wait(writer_pid[0]),"Stock writer did not wait for the product lock held by cycle capture.")
            finally:
                allow_snapshot.set()
            cycle_id=cycle_future.result(timeout=15)
            self.assertTrue(writer_future.result(timeout=15))
        captured=Stocktake.objects.filter(cycle_id=cycle_id).get(location=self.location).lines.get(product=self.product).expected_quantity
        self.assertEqual(captured,Decimal("5.000"))
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("7.000"))

    def test_concurrent_replay_of_one_request_key_creates_one_receipt(self):
        key = uuid.uuid4()
        barrier = Barrier(2)
        def receive():
            try:
                barrier.wait(timeout=10)
                _, created = apply_stock_transaction(organization=self.organization, actor=self.user, product_id=self.product.pk, kind="receive", changes=[(self.location, Decimal("3"))], reason="Same request", idempotency_key=key)
                return created
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: receive(), range(2)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(StockBalance.objects.get(product=self.product, location=self.location).on_hand, Decimal("8.000"))
        self.assertEqual(StockTransaction.objects.filter(organization=self.organization).count(), 2)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 2)

    def test_concurrent_stocktake_post_is_single_and_atomic(self):
        stocktake=create_stocktake(organization=self.organization,actor=self.user,location_id=self.location.pk)
        line=stocktake.lines.get()
        record_stocktake_count(organization=self.organization,actor=self.user,line_id=line.pk,raw_quantity="3")
        barrier=Barrier(2)
        def post():
            try:
                barrier.wait(timeout=10)
                post_stocktake(organization=self.organization,actor=self.user,stocktake_id=stocktake.pk)
                return True
            except StockError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results=list(executor.map(lambda _: post(),range(2)))
        self.assertEqual(results.count(True),1)
        self.assertEqual(Stocktake.objects.get(pk=stocktake.pk).status,Stocktake.Status.POSTED)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("3.000"))
        self.assertEqual(StockTransaction.objects.filter(reason=f"Stocktake #{stocktake.pk} variance").count(),1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_worksheet_import_and_receipt_preserve_stale_count_safeguard(self):
        stocktake=create_stocktake(organization=self.organization,actor=self.user,location_id=self.location.pk)
        worksheet=list(csv.reader(io.StringIO(stocktake_worksheet_csv(organization=self.organization,stocktake=stocktake))))
        worksheet[1][-1]="4"
        content=io.StringIO(newline="")
        csv.writer(content).writerows(worksheet)
        barrier=Barrier(2)
        def import_count():
            try:
                barrier.wait(timeout=10)
                record_stocktake_csv_counts(organization=self.organization,actor=self.user,stocktake_id=stocktake.pk,content=content.getvalue().encode())
                return True
            except StockError:
                return False
            finally:
                connections.close_all()
        def receive():
            try:
                barrier.wait(timeout=10)
                apply_stock_transaction(organization=self.organization,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("1"))],reason="Receipt during count",idempotency_key=uuid.uuid4())
                return True
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            import_future=executor.submit(import_count)
            receive_future=executor.submit(receive)
            imported,received=import_future.result(),receive_future.result()
        self.assertTrue(received)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("6.000"))
        self.assertIsNone(Stocktake.objects.get(pk=stocktake.pk).posted_at)
        saved_count=StocktakeLine.objects.get(stocktake=stocktake,product=self.product).counted_quantity
        self.assertEqual(saved_count,Decimal("4.000") if imported else None)
        if imported:
            with self.assertRaisesMessage(StockError,"Stock moved after the count began"):
                post_stocktake(organization=self.organization,actor=self.user,stocktake_id=stocktake.pk)

    def test_concurrent_reorder_reconciliation_creates_one_active_alert(self):
        from .alerts import reconcile_reorder_alerts
        ReorderRule.objects.create(organization=self.organization,product=self.product,location=self.location,reorder_point=Decimal("6"),target_level=Decimal("7"))
        barrier=Barrier(2)
        def reconcile():
            try:
                barrier.wait(timeout=10)
                reconcile_reorder_alerts(self.organization)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda _: reconcile(),range(2)))
        self.assertEqual(ReorderAlert.objects.filter(rule__organization=self.organization,status=ReorderAlert.Status.ACTIVE).count(),1)
        self.assertEqual(ReorderAlert.objects.filter(rule__organization=self.organization).count(),1)
