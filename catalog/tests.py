from django.contrib.auth.models import User
from django.db import IntegrityError, transaction, close_old_connections, connections
from decimal import Decimal
import uuid
from unittest.mock import patch
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from accounts.models import Membership, Organization
from .codes import compressed_name
from .models import Category, Product, ProductCode, StockLocation
from .services import CodeConflict, create_product, search_products, update_product, products_with_quantity_history
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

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

    def test_configured_product_limit_blocks_new_active_products_but_not_archived_replacements(self):
        from billing.models import BillingPlan, OrganizationSubscription
        first=create_product(organization=self.organization,actor=self.user,category=self.category,name="First item")
        plan=BillingPlan.objects.create(code="catalog-limit-test",name="Catalog limit test",module_codes=[],
            feature_limits={"products":1},period_days=30)
        OrganizationSubscription.objects.create(organization=self.organization,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        with self.assertRaisesMessage(ValueError,"configured limit of 1 active product"):
            create_product(organization=self.organization,actor=self.user,category=self.category,name="Blocked item")
        self.assertEqual(Product.objects.filter(organization=self.organization,is_archived=False).count(),1)
        first.is_archived=True; first.save(update_fields=("is_archived",))
        replacement=create_product(organization=self.organization,actor=self.user,category=self.category,name="Replacement item")
        self.assertFalse(replacement.is_archived)

    def test_product_limit_is_unlimited_without_subscription_or_without_configured_key(self):
        from billing.models import BillingPlan, OrganizationSubscription
        create_product(organization=self.organization,actor=self.user,category=self.category,name="Legacy item")
        plan=BillingPlan.objects.create(code="unlimited-test",name="No product limit",module_codes=[],
            feature_limits={"members":4},period_days=30)
        OrganizationSubscription.objects.create(organization=self.organization,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        created=create_product(organization=self.organization,actor=self.user,category=self.category,name="Another item")
        self.assertTrue(created.pk)

    def test_category_names_are_unique_case_insensitively(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Category.objects.create(organization=self.organization, name="filters", code_prefix="FLT")

    def test_unit_can_change_before_use_but_is_locked_after_stock_history(self):
        from inventory.services import apply_stock_transaction
        product=create_product(organization=self.organization,actor=self.user,category=self.category,name="Unit controlled part")
        update_product(organization=self.organization,actor=self.user,product=product,category=self.category,name=product.name,unit="box")
        self.assertEqual(Product.objects.get(pk=product.pk).unit,"box")
        location=StockLocation.objects.create(organization=self.organization,name="Main",code="MAIN")
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("3"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        product.refresh_from_db()
        with self.assertRaisesMessage(ValueError,"already has stock or commercial quantity history"):
            update_product(organization=self.organization,actor=self.user,product=product,category=self.category,name=product.name,unit="carton")
        self.assertEqual(Product.objects.get(pk=product.pk).unit,"box")

    def test_unit_history_guard_covers_count_rules_and_commercial_lines(self):
        from inventory.models import ReorderRule
        from inventory.stocktakes import create_stocktake
        from commerce.models import Party, Quote, QuoteLine
        from commerce.services import create_order, create_purchase_order
        counted=create_product(organization=self.organization,actor=self.user,category=self.category,name="Counted unit")
        stocktake_location=StockLocation.objects.create(organization=self.organization,name="Count location",code="COUNT")
        stocktake=create_stocktake(organization=self.organization,actor=self.user,location_id=stocktake_location.pk)
        configured=create_product(organization=self.organization,actor=self.user,category=self.category,name="Rule unit")
        ReorderRule.objects.create(organization=self.organization,product=configured,location=stocktake_location,reorder_point=1,target_level=2)
        quoted=create_product(organization=self.organization,actor=self.user,category=self.category,name="Quote unit")
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Unit history customer")
        quote=Quote.objects.create(organization=self.organization,customer=customer,created_by=self.user)
        QuoteLine.objects.create(quote=quote,product=quoted,description=quoted.name,quantity=Decimal("2"),unit_price=Decimal("1.00"))
        ordered=create_product(organization=self.organization,actor=self.user,category=self.category,name="Ordered unit")
        from inventory.services import apply_stock_transaction
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=ordered.pk,kind="receive",
            changes=[(stocktake_location,Decimal("5"))],reason="Opening stock for unit-history test",idempotency_key=uuid.uuid4())
        create_order(organization=self.organization,actor=self.user,customer=customer,location=stocktake_location,lines=[(ordered.pk,"2","1.00")])
        purchased=create_product(organization=self.organization,actor=self.user,category=self.category,name="Purchased unit")
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Unit history supplier")
        create_purchase_order(organization=self.organization,actor=self.user,supplier=supplier,location=stocktake_location,lines=[(purchased.pk,"3")])
        expected={counted.pk,configured.pk,quoted.pk,ordered.pk,purchased.pk}
        self.assertEqual(set(products_with_quantity_history(expected)),expected)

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

    def test_bulk_edit_rejects_unit_changes_after_stock_quantities_exist(self):
        from inventory.services import apply_stock_transaction
        product=create_product(organization=self.organization,actor=self.user,category=self.category,name="Measured part")
        location=StockLocation.objects.create(organization=self.organization,name="Measured warehouse",code="MEASURE")
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("4"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        self.client.force_login(self.user)
        response=self.client.post(reverse("product_bulk_edit"),{"products":[product.pk],"unit":"box"})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"already have stock or commercial quantity history")
        product.refresh_from_db()
        self.assertEqual(product.unit,"each")
        detail=self.client.get(reverse("product_edit",args=(product.pk,)))
        self.assertTrue(detail.context["form"].fields["unit"].disabled)
        self.assertContains(detail,"Locked because this product already has stock or commercial quantity history")
        response=self.client.post(reverse("product_edit",args=(product.pk,)),{
            "category":self.category.pk,"name":product.name,"alternate_codes":"","unit":"box",
            "description":"","preferred_supplier":"",
        })
        self.assertEqual(response.status_code,302)
        product.refresh_from_db()
        self.assertEqual(product.unit,"each")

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


@skipUnlessDBFeature("has_select_for_update")
class ProductLimitConcurrencyTests(TransactionTestCase):
    reset_sequences=True

    def test_concurrent_creation_cannot_overshoot_configured_product_limit(self):
        from billing.models import BillingPlan, OrganizationSubscription
        user=User.objects.create_user(username="limit-race-owner",password="test-pass-12345")
        organization=Organization.objects.create(name="Product limit race")
        Membership.objects.create(user=user,organization=organization,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=organization,name="Race parts",code_prefix="RAC")
        plan=BillingPlan.objects.create(code="product-limit-race",name="Product limit race",module_codes=[],
            feature_limits={"products":1},period_days=30)
        OrganizationSubscription.objects.create(organization=organization,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        barrier=Barrier(2)

        def create(index):
            close_old_connections()
            try:
                actor=User.objects.get(pk=user.pk)
                org=Organization.objects.get(pk=organization.pk)
                local_category=Category.objects.get(pk=category.pk)
                barrier.wait(timeout=5)
                try:
                    product=create_product(organization=org,actor=actor,category=local_category,
                        name=f"Concurrent product {index}")
                    return ("created",product.pk)
                except ValueError as error:
                    return ("blocked",str(error))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(create,(1,2)))
        self.assertEqual(sorted(result[0] for result in results),["blocked","created"])
        self.assertEqual(Product.objects.filter(organization=organization,is_archived=False).count(),1)
