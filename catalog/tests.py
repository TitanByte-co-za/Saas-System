from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from decimal import Decimal
import uuid
from unittest.mock import patch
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

    def test_workspace_product_search_resolves_alias_and_shows_tenant_location_availability(self):
        from commerce.models import Party, SupplierProductCode
        from inventory.models import StockBalance
        from inventory.services import apply_stock_transaction
        product=create_product(organization=self.organization,actor=self.user,category=self.category,name="Oil Filter",
            existing_code="SEARCH01",alternate_codes=["SUP-SEARCH-1"])
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Local supplier")
        SupplierProductCode.objects.create(organization=self.organization,supplier=supplier,product=product,code="VENDOR-SEARCH-1")
        location=StockLocation.objects.create(organization=self.organization,name="Main",code="MAIN")
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("7"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        other=Organization.objects.create(name="Beta")
        other_user=User.objects.create_user(username="search-beta",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        other_category=Category.objects.create(organization=other,name="Filters",code_prefix="BET")
        create_product(organization=other,actor=other_user,category=other_category,name="Private Oil Filter",existing_code="SEARCH01")
        foreign_supplier=Party.objects.create(organization=other,kind=Party.Kind.SUPPLIER,name="Foreign supplier")
        foreign_product=create_product(organization=other,actor=other_user,category=other_category,name="Private vendor item",existing_code="PRIVATE-VENDOR")
        SupplierProductCode.objects.create(organization=other,supplier=foreign_supplier,product=foreign_product,code="VENDOR-SEARCH-1")
        self.client.force_login(self.user)
        response=self.client.get(reverse("product_search"),{"q":"SUP-SEARCH-1"})
        self.assertEqual(response.status_code,200)
        self.assertIn("no-store",response["Cache-Control"])
        self.assertContains(response,"Oil Filter")
        self.assertContains(response,"SUP-SEARCH-1")
        self.assertContains(response,"7.000 on hand, 0.000 reserved, 7.000 available")
        self.assertNotContains(response,"Private Oil Filter")
        supplier_response=self.client.get(reverse("product_search"),{"q":"vendor-search-1"})
        self.assertContains(supplier_response,"Oil Filter")
        self.assertContains(supplier_response,"Local supplier")
        self.assertContains(supplier_response,"VENDOR-SEARCH-1")
        self.assertNotContains(supplier_response,"Private vendor item")
        catalogue_response=self.client.get(reverse("product_list"),{"q":"VENDOR-SEARCH-1"})
        self.assertContains(catalogue_response,"Oil Filter")
        self.assertContains(catalogue_response,"Local supplier")
        self.assertContains(response,reverse("product_search"))
        Membership.objects.filter(organization=self.organization,user=self.user).update(role=Membership.Role.READ_ONLY)
        self.assertNotContains(self.client.get(reverse("product_search")),"Record stock")

    def test_product_list_summarizes_recorded_stock_across_locations_and_marks_missing_balances(self):
        from commerce.models import Party
        from commerce.services import create_order
        from inventory.services import apply_stock_transaction
        stocked=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Multi-location part",existing_code="MULTI-01")
        empty=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Not yet stocked",existing_code="EMPTY-01")
        main=StockLocation.objects.create(organization=self.organization,name="Main",code="MAIN")
        branch=StockLocation.objects.create(organization=self.organization,name="Branch",code="BRANCH")
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=stocked.pk,kind="receive",
            changes=[(main,Decimal("7"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=stocked.pk,kind="receive",
            changes=[(branch,Decimal("4"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="List customer")
        create_order(organization=self.organization,actor=self.user,customer=customer,location=main,
            lines=[(stocked.pk,"3","1.00")])
        self.client.force_login(self.user)
        response=self.client.get(reverse("product_list"))
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"11.000 on hand")
        self.assertContains(response,"3.000 reserved")
        self.assertContains(response,"8.000 available")
        self.assertContains(response,"Total at recorded locations")
        self.assertContains(response,"No balance records")
        self.assertContains(response,"Not yet stocked")

    def test_product_label_selection_and_render_are_tenant_scoped_and_read_only(self):
        from inventory.models import StockBalance, StockTransaction
        import segno
        own=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Oil Filter",existing_code="LABEL-01")
        second=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Air Filter",existing_code="LABEL-02")
        other=Organization.objects.create(name="Beta")
        other_user=User.objects.create_user(username="label-beta",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        other_category=Category.objects.create(organization=other,name="Filters",code_prefix="BET")
        private=create_product(organization=other,actor=other_user,category=other_category,
            name="Private label",existing_code="PRIVATE-QR")
        archived=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Archived label",existing_code="ARCHIVE-QR")
        archived.is_archived=True
        archived.save(update_fields=("is_archived","updated_at"))
        self.client.force_login(self.user)

        picker=self.client.get(reverse("product_label_select"))
        self.assertContains(picker,"Oil Filter")
        self.assertNotContains(picker,"Private label")
        self.assertNotContains(picker,"Archived label")
        self.assertEqual(self.client.get(reverse("product_labels"),{"product":archived.pk}).status_code,404)
        self.assertEqual(self.client.get(reverse("product_labels"),{"product":private.pk}).status_code,404)

        before=(Product.objects.count(),ProductCode.objects.count(),StockBalance.objects.count(),
            StockTransaction.objects.count(),own.updated_at,second.updated_at)
        with patch("catalog.views.segno.make_qr",wraps=segno.make_qr) as make_qr:
            response=self.client.get(reverse("product_labels"),{"product":[str(own.pk),str(second.pk)]})
        self.assertEqual(response.status_code,200)
        self.assertEqual([call.args[0] for call in make_qr.call_args_list],["LABEL-01","LABEL-02"])
        self.assertContains(response,"data:image/svg+xml")
        self.assertContains(response,"Oil Filter")
        self.assertContains(response,"LABEL-01")
        self.assertContains(response,"Air Filter")
        self.assertContains(response,"LABEL-02")
        self.assertIn("no-store",response["Cache-Control"])
        after=(Product.objects.count(),ProductCode.objects.count(),StockBalance.objects.count(),
            StockTransaction.objects.count(),Product.objects.get(pk=own.pk).updated_at,
            Product.objects.get(pk=second.pk).updated_at)
        self.assertEqual(after,before)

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
