import csv
import io
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Organization
from catalog.models import Category, Product
from catalog.services import create_product
from inventory.models import StockMovement, StockReservation

from .models import Party, PurchaseOrder, SupplierOfferObservation
from .supplier_offer_services import SupplierOfferError, record_supplier_offer


@override_settings(STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
    "staticfiles":{"BACKEND":"django.contrib.staticfiles.storage.StaticFilesStorage"}})
class SupplierOfferTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_user(username="offer-owner",password="Offer-pass-12345")
        self.staff=User.objects.create_user(username="offer-staff",password="Offer-pass-12345")
        self.org=Organization.objects.create(name="Offer workspace")
        Membership.objects.create(user=self.owner,organization=self.org,role=Membership.Role.OWNER)
        Membership.objects.create(user=self.staff,organization=self.org,role=Membership.Role.STAFF)
        category=Category.objects.create(organization=self.org,name="Parts",code_prefix="PAR")
        self.product=create_product(organization=self.org,actor=self.owner,category=category,name="Oil filter")
        self.supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Metro Parts")
        self.client=Client()
        self.client.force_login(self.owner)

    def record(self,**overrides):
        values=dict(organization=self.org,actor=self.owner,supplier_id=self.supplier.pk,product_id=self.product.pk,
            evidence_type=SupplierOfferObservation.EvidenceType.SUPPLIER_QUOTE,unit_price_amount=Decimal("17.250000"),
            currency_code="zar",quantity_threshold=Decimal("5.000"),unit_snapshot=self.product.unit,
            availability=SupplierOfferObservation.Availability.AVAILABLE,provenance="Supplier email Q-204",
            valid_until=timezone.localdate()+timedelta(days=7))
        values.update(overrides)
        return record_supplier_offer(**values)

    def test_records_source_currency_quantity_availability_and_expiry_and_groups_same_currency(self):
        current=self.record()
        old=self.record(unit_price_amount=Decimal("18.50"),quantity_threshold=Decimal("1"),
            valid_until=timezone.localdate()-timedelta(days=1),provenance="Older supplier email Q-198")
        lower=self.record(unit_price_amount=Decimal("16.00"),quantity_threshold=Decimal("5"),
            provenance="Second supplier quote Q-205")
        estimate=self.record(evidence_type=SupplierOfferObservation.EvidenceType.ESTIMATE,
            currency_code="USD",availability=SupplierOfferObservation.Availability.UNVERIFIED,
            valid_until=None,provenance="Estimate from public catalogue; not confirmed")
        self.assertEqual(current.currency_code,"ZAR")
        self.assertEqual(current.unit_snapshot,self.product.unit)
        self.assertEqual(current.comparison_status,"Quote within recorded expiry")
        self.assertEqual(old.comparison_status,"Quote expired")
        self.assertEqual(estimate.comparison_status,"Estimate; unconfirmed")
        response=self.client.get(reverse("supplier_offer_list"))
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"Quote within recorded expiry")
        self.assertContains(response,"Quote expired")
        self.assertContains(response,"Estimate; unconfirmed")
        self.assertContains(response,"USD")
        groups=response.context["groups"]
        self.assertEqual({(group["product"].pk,group["currency_code"]) for group in groups},
            {(self.product.pk,"ZAR"),(self.product.pk,"USD")})
        zar_group=next(group for group in groups if group["currency_code"]=="ZAR")
        self.assertEqual(len(zar_group["offers"]),3)
        five_unit_tier=[offer.unit_price_amount for offer in zar_group["offers"]
            if offer.quantity_threshold==Decimal("5.000")]
        self.assertEqual(five_unit_tier,[Decimal("16.00"),Decimal("17.250000")])
        self.assertEqual(self.client.get(reverse("supplier_offer_list"),{"currency":"USD"}).context["groups"][0]["currency_code"],"USD")

    def test_history_is_append_only_through_model_and_default_manager(self):
        offer=self.record()
        offer.unit_price_amount=Decimal("1.00")
        with self.assertRaisesMessage(TypeError,"append-only"):
            offer.save()
        with self.assertRaisesMessage(TypeError,"append-only"):
            SupplierOfferObservation.objects.filter(pk=offer.pk).update(unit_price_amount=Decimal("1"))
        with self.assertRaisesMessage(TypeError,"append-only"):
            SupplierOfferObservation.objects.filter(pk=offer.pk).delete()
        with self.assertRaisesMessage(TypeError,"append-only"):
            offer.delete()
        self.assertEqual(SupplierOfferObservation.objects.get(pk=offer.pk).unit_price_amount,Decimal("17.250000"))

    def test_comparison_page_caps_each_group_but_csv_retains_complete_history(self):
        for index in range(101):
            self.record(unit_price_amount=Decimal("17.25")+Decimal(index)/Decimal("100"),
                provenance=f"Historical reference {index}")
        response=self.client.get(reverse("supplier_offer_list"),{"product":self.product.pk,"currency":"ZAR"})
        self.assertEqual(response.status_code,200)
        group=response.context["groups"][0]
        self.assertEqual(len(group["offers"]),100)
        self.assertTrue(group["has_more"])
        self.assertContains(response,"Showing the first 100 observations")
        export=self.client.get(reverse("supplier_offer_export"))
        rows=list(csv.reader(io.StringIO(b"".join(export.streaming_content).decode())))
        self.assertEqual(len(rows)-1,101)

    def test_rejects_foreign_product_supplier_customer_and_wrong_unit(self):
        other=Organization.objects.create(name="Private offers")
        other_user=User.objects.create_user(username="offer-other",password="Offer-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=other,actor=other_user,category=category,name="Secret product")
        foreign_supplier=Party.objects.create(organization=other,kind=Party.Kind.SUPPLIER,name="Private supplier")
        customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Not a supplier")
        for overrides in (
            {"product_id":foreign_product.pk},
            {"supplier_id":foreign_supplier.pk},
            {"supplier_id":customer.pk},
            {"unit_snapshot":"obsolete-unit"},
        ):
            with self.subTest(overrides=overrides),self.assertRaises(SupplierOfferError):
                self.record(**overrides)
        self.assertFalse(SupplierOfferObservation.objects.exists())

    def test_requires_positive_threshold_nonnegative_price_and_three_letter_currency(self):
        for values in (
            {"quantity_threshold":Decimal("0")},
            {"unit_price_amount":Decimal("-0.01")},
            {"currency_code":"ZAR1"},
            {"unit_price_amount":Decimal("1.0000001")},
            {"quantity_threshold":Decimal("1.0001")},
            {"unit_price_amount":Decimal("100000000000000.000000")},
            {"quantity_threshold":Decimal("1000000000000000.000")},
        ):
            with self.subTest(values=values),self.assertRaises(SupplierOfferError):
                self.record(**values)
        with self.assertRaisesMessage(SupplierOfferError,"could not be saved"):
            self.record(evidence_type=SupplierOfferObservation.EvidenceType.ESTIMATE,
                availability=SupplierOfferObservation.Availability.AVAILABLE)

    def test_create_route_records_observation_but_does_not_create_purchase_or_stock_effect(self):
        self.client.get(reverse("supplier_offer_create"),{"product":self.product.pk})
        before_movements=StockMovement.objects.count()
        before_reservations=StockReservation.objects.count()
        payload={"supplier":self.supplier.pk,"product":self.product.pk,"evidence_type":"supplier_quote",
            "unit_price_amount":"12.345678","currency_code":"gbp","quantity_threshold":"2.500",
            "unit_snapshot":self.product.unit,"availability":"limited","provenance":"Quote attachment ref M-59",
            "valid_until":(timezone.localdate()+timedelta(days=2)).isoformat()}
        response=self.client.post(reverse("supplier_offer_create"),payload)
        offer=SupplierOfferObservation.objects.get()
        self.assertEqual(response.status_code,302)
        self.assertEqual(offer.currency_code,"GBP")
        self.assertEqual(offer.unit_price_amount,Decimal("12.345678"))
        self.assertFalse(PurchaseOrder.objects.exists())
        self.assertEqual(StockMovement.objects.count(),before_movements)
        self.assertEqual(StockReservation.objects.count(),before_reservations)

    def test_only_manager_roles_can_record_but_staff_can_compare(self):
        self.client.force_login(self.staff)
        response=self.client.get(reverse("supplier_offer_list"))
        self.assertEqual(response.status_code,200)
        self.assertRedirects(self.client.post(reverse("supplier_offer_create"),{}),reverse("dashboard"))
        self.assertFalse(SupplierOfferObservation.objects.exists())

    def test_list_and_csv_are_tenant_scoped_and_csv_neutralizes_formula_text(self):
        self.record(provenance="=IMPORTXML(\"x\")")
        other=Organization.objects.create(name="Export private")
        other_user=User.objects.create_user(username="offer-private",password="Offer-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Private",code_prefix="PRV")
        private_product=create_product(organization=other,actor=other_user,category=category,name="PRIVATE-OFFER-ITEM")
        private_supplier=Party.objects.create(organization=other,kind=Party.Kind.SUPPLIER,name="PRIVATE-OFFER-SUPPLIER")
        record_supplier_offer(organization=other,actor=other_user,supplier_id=private_supplier.pk,product_id=private_product.pk,
            evidence_type="historical",unit_price_amount="8.00",currency_code="USD",quantity_threshold="1",
            unit_snapshot=private_product.unit,availability="unknown",provenance="Private offer")
        response=self.client.get(reverse("supplier_offer_list"))
        self.assertNotContains(response,"PRIVATE-OFFER-ITEM")
        export=self.client.get(reverse("supplier_offer_export"))
        content=b"".join(export.streaming_content).decode()
        rows=list(csv.reader(io.StringIO(content)))
        self.assertEqual(export["Cache-Control"],"private, no-store")
        self.assertIn("'=IMPORTXML",content)
        self.assertNotIn("PRIVATE-OFFER-ITEM",content)
        self.assertEqual(rows[1][5],"17.250000")

    def test_model_rejects_malformed_tenant_relations(self):
        from django.core.exceptions import ValidationError
        other=Organization.objects.create(name="Model tenant mismatch")
        other_user=User.objects.create_user(username="offer-mismatch",password="Offer-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=other,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=other,actor=other_user,category=category,name="Foreign product")
        with self.assertRaises(ValidationError) as raised:
            SupplierOfferObservation(organization=self.org,supplier=self.supplier,product=foreign_product,
                evidence_type="supplier_quote",unit_price_amount=Decimal("1"),currency_code="USD",
                quantity_threshold=Decimal("1"),unit_snapshot=self.product.unit,availability="unknown",
                provenance="Ref",created_by=self.owner).full_clean()
        self.assertIn("product",raised.exception.message_dict)
