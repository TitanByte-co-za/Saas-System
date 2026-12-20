from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from decimal import Decimal
import uuid
from django.test import TestCase
from django.urls import reverse
from accounts.models import Membership, Organization
from .codes import compressed_name
from .models import Category, Product, ProductCode, StockLocation
from .services import CodeConflict, create_product, search_products

class CatalogTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="owner", password="test-pass-12345")
        self.organization = Organization.objects.create(name="Alpha")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        self.category = Category.objects.create(organization=self.organization, name="Filters", code_prefix="FIL")

    def test_default_code_uses_category_product_initials_and_collision_suffix(self):
        first = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter")
        second = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter")
        self.assertEqual(first.primary_code, "FILOF01")
        self.assertEqual(second.primary_code, "FILOF02")
        self.assertEqual(compressed_name("10mm Drill Bit"), "10MMDB")

    def test_category_names_are_unique_case_insensitively(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Category.objects.create(organization=self.organization, name="filters", code_prefix="FLT")

    def test_existing_code_is_preserved_and_alias_search_resolves_same_product(self):
        product = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter", existing_code="old-8921", alternate_codes=["OL-4420"])
        self.assertEqual(product.primary_code, "OLD-8921")
        self.assertEqual(list(search_products(organization=self.organization, query="OL-4420")), [product])
        self.assertEqual(ProductCode.objects.filter(product=product).count(), 2)

    def test_primary_and_aliases_cannot_conflict_inside_tenant(self):
        create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter", existing_code="X1")
        with self.assertRaises(CodeConflict):
            create_product(organization=self.organization, actor=self.user, category=self.category, name="Air Filter", alternate_codes=["X1"])
        self.assertEqual(Product.objects.filter(organization=self.organization).count(), 1)

    def test_same_code_can_exist_in_another_tenant(self):
        other = Organization.objects.create(name="Beta")
        other_user = User.objects.create_user(username="beta", password="test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        other_category = Category.objects.create(organization=other, name="Filters", code_prefix="FIL")
        first = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter", existing_code="SHARED1")
        second = create_product(organization=other, actor=other_user, category=other_category, name="Oil Filter", existing_code="SHARED1")
        self.assertNotEqual(first.pk, second.pk)

    def test_product_detail_and_search_are_tenant_scoped(self):
        other = Organization.objects.create(name="Beta")
        other_user = User.objects.create_user(username="beta", password="test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        other_category = Category.objects.create(organization=other, name="Filters", code_prefix="FIL")
        other_product = create_product(organization=other, actor=other_user, category=other_category, name="Private Part", existing_code="PRIVATE1")
        self.client.force_login(self.user)
        response = self.client.get(reverse("product_detail", args=(other_product.pk,)))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(reverse("product_list"), {"q": "PRIVATE1"})
        self.assertNotContains(response, "Private Part")

    def test_product_detail_shows_reserved_and_available_stock_per_recorded_location(self):
        from commerce.models import Party
        from commerce.services import create_order
        from inventory.services import apply_stock_transaction
        product=create_product(organization=self.organization,actor=self.user,category=self.category,name="Counted filter")
        location=StockLocation.objects.create(organization=self.organization,name="Main warehouse",code="MAIN")
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("8"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Reserved stock customer")
        create_order(organization=self.organization,actor=self.user,customer=customer,location=location,lines=[(product.pk,"3","1.00")])
        self.client.force_login(self.user)
        response=self.client.get(reverse("product_detail",args=(product.pk,)))
        self.assertEqual(response.status_code,200)
        balance=response.context["balances"][0]
        self.assertEqual((balance.on_hand,balance.reserved,balance.available),
            (Decimal("8.000"),Decimal("3.000"),Decimal("5.000")))
        self.assertContains(response,"Reserved")
        self.assertContains(response,"Available")

    def test_bulk_edit_changes_only_selected_products_and_preserves_codes(self):
        from inventory.models import StockBalance
        first=create_product(organization=self.organization,actor=self.user,category=self.category,name="First filter",existing_code="FILTER1")
        second=create_product(organization=self.organization,actor=self.user,category=self.category,name="Second filter",existing_code="FILTER2")
        category=Category.objects.create(organization=self.organization,name="Tools",code_prefix="TOL")
        self.client.force_login(self.user)
        response=self.client.post(reverse("product_bulk_edit"),{"products":[first.pk,second.pk],"category":category.pk,"unit":"box"})
        self.assertRedirects(response,reverse("product_list"))
        first.refresh_from_db(); second.refresh_from_db()
        self.assertEqual(first.category_id,category.pk); self.assertEqual(first.unit,"box")
        self.assertEqual(second.category_id,category.pk); self.assertEqual(second.unit,"box")
        self.assertEqual(first.primary_code,"FILTER1"); self.assertEqual(second.primary_code,"FILTER2")
        self.assertFalse(StockBalance.objects.filter(product__in=(first,second)).exists())
        unchanged=create_product(organization=self.organization,actor=self.user,category=self.category,name="Third filter",existing_code="FILTER3")
        response=self.client.post(reverse("product_bulk_edit"),{"products":[first.pk,unchanged.pk],"unit":""})
        self.assertEqual(response.status_code,200)
        unchanged.refresh_from_db()
        self.assertEqual(unchanged.category_id,self.category.pk)

    def test_bulk_edit_rejects_foreign_and_archived_products_without_changes(self):
        foreign=Organization.objects.create(name="Foreign")
        foreign_user=User.objects.create_user(username="foreign-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Tools",code_prefix="TOL")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Private tool")
        own=create_product(organization=self.organization,actor=self.user,category=self.category,name="Local tool")
        own.is_archived=True; own.save(update_fields=("is_archived",))
        self.client.force_login(self.user)
        for product in (foreign_product,own):
            response=self.client.post(reverse("product_bulk_edit"),{"products":[product.pk],"unit":"carton"})
            self.assertEqual(response.status_code,200)
        own.refresh_from_db()
        self.assertEqual(own.unit,"each")

    def test_read_only_members_cannot_bulk_edit_products(self):
        product=create_product(organization=self.organization,actor=self.user,category=self.category,name="Read only part")
        Membership.objects.filter(user=self.user,organization=self.organization).update(role=Membership.Role.READ_ONLY)
        self.client.force_login(self.user)
        response=self.client.post(reverse("product_bulk_edit"),{"products":[product.pk],"unit":"box"})
        self.assertRedirects(response,reverse("dashboard"))
        product.refresh_from_db()
        self.assertEqual(product.unit,"each")

    def test_archive_and_restore_preserve_product_identity_and_codes(self):
        product = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter")
        self.client.force_login(self.user)
        response = self.client.post(reverse("product_archive", args=(product.pk,)))
        self.assertRedirects(response, reverse("product_list"))
        product.refresh_from_db()
        code = product.primary_code
        self.assertTrue(product.is_archived)
        self.assertEqual(ProductCode.objects.filter(product=product).count(), 1)
        self.assertNotContains(self.client.get(reverse("product_list")), product.name)
        self.assertContains(self.client.get(reverse("product_list") + "?archived=1"), product.name)
        response = self.client.post(reverse("product_restore", args=(product.pk,)))
        self.assertRedirects(response, reverse("product_detail", args=(product.pk,)))
        product.refresh_from_db()
        self.assertFalse(product.is_archived)
        self.assertEqual(product.primary_code, code)
        self.assertContains(self.client.get(reverse("product_list")), product.name)
        self.assertNotContains(self.client.get(reverse("product_list") + "?archived=1"), product.name)

    def test_renaming_keeps_primary_code_and_old_aliases(self):
        product = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter", alternate_codes=["FIL-8921"])
        primary = product.primary_code
        self.client.force_login(self.user)
        response = self.client.post(reverse("product_edit", args=(product.pk,)), {
            "category": self.category.pk, "name": "Premium Oil Filter", "alternate_codes": "FIL-8921\nSUP-88",
            "unit": "each", "description": "Updated details",
        })
        self.assertRedirects(response, reverse("product_detail", args=(product.pk,)))
        product.refresh_from_db()
        self.assertEqual(product.name, "Premium Oil Filter")
        self.assertEqual(product.primary_code, primary)
        self.assertSetEqual(set(product.codes.values_list("code", flat=True)), {primary, "FIL-8921", "SUP-88"})

    def test_product_edit_get_form_is_prefilled(self):
        product = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter", alternate_codes=["FIL-8921"])
        self.client.force_login(self.user)
        response = self.client.get(reverse("product_edit", args=(product.pk,)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"]["name"].value(), "Oil Filter")
        self.assertEqual(response.context["form"]["alternate_codes"].value(), "FIL-8921")

    def test_product_edit_saves_tenant_scoped_preferred_supplier(self):
        from commerce.models import Party, ProductSupplierPreference
        product = create_product(organization=self.organization, actor=self.user, category=self.category, name="Oil Filter")
        supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Parts Co")
        self.client.force_login(self.user)
        response = self.client.post(reverse("product_edit", args=(product.pk,)), {
            "category": self.category.pk, "name": product.name, "alternate_codes": "",
            "unit": "each", "description": "", "preferred_supplier": supplier.pk,
        })
        self.assertRedirects(response, reverse("product_detail", args=(product.pk,)))
        self.assertEqual(ProductSupplierPreference.objects.get(product=product).supplier_id, supplier.pk)
        second_supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Backup parts")
        for selected_supplier in (supplier, second_supplier):
            response = self.client.post(reverse("product_edit", args=(product.pk,)), {
                "category": self.category.pk, "name": product.name, "alternate_codes": "",
                "unit": "each", "description": "", "preferred_supplier": selected_supplier.pk,
            })
            self.assertRedirects(response, reverse("product_detail", args=(product.pk,)))
            self.assertEqual(ProductSupplierPreference.objects.get(product=product).supplier_id, selected_supplier.pk)
        foreign = Organization.objects.create(name="Elsewhere")
        foreign_supplier = Party.objects.create(organization=foreign, kind=Party.Kind.SUPPLIER, name="Private vendor")
        response = self.client.post(reverse("product_edit", args=(product.pk,)), {
            "category": self.category.pk, "name": product.name, "alternate_codes": "",
            "unit": "each", "description": "", "preferred_supplier": foreign_supplier.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ProductSupplierPreference.objects.get(product=product).supplier_id, second_supplier.pk)

    def test_catalogue_results_are_paginated(self):
        for number in range(52):
            create_product(organization=self.organization, actor=self.user, category=self.category, name=f"Product {number:03d}", existing_code=f"PART{number:03d}")
        self.client.force_login(self.user)
        first = self.client.get(reverse("product_list"))
        second = self.client.get(reverse("product_list"), {"page": "2"})
        self.assertEqual(len(first.context["products"]), 50)
        self.assertEqual(len(second.context["products"]), 2)
