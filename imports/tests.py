import io
import json
import csv
import uuid
from datetime import timedelta
from decimal import Decimal
from openpyxl import Workbook
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.db import close_old_connections, connections
from django.utils import timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from accounts.models import Membership, Organization
from catalog.models import Category, Product, ProductCode, StockLocation
from catalog.services import create_product
from inventory.models import StockBalance, StockTransaction
from inventory.services import apply_stock_transaction
from commerce.models import Party, PurchaseOrder, SalesOrder, SalesOrderLine
from commerce.reporting import COMMERCIAL_EXPORT_COLUMNS
from .purchase_order_import import PurchaseOrderImportError, stage_purchase_order_import, commit_purchase_order_import
from .models import ImportBatch, SalesOrderImportBatch
from .services import ImportValidationError, csv_safe, correct_import_row, use_existing_import_product, preview_import, commit_import

class DraftPurchaseOrderMigrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="po-owner", password="test-pass-12345")
        self.organization = Organization.objects.create(name="PO migration workspace")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        self.category = Category.objects.create(organization=self.organization, name="Parts", code_prefix="PRT")
        self.location = StockLocation.objects.create(organization=self.organization, name="Main", code="MAIN")
        self.supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Exact Supplier")
        self.product = create_product(organization=self.organization, actor=self.user, category=self.category,
            name="Oil filter description", unit="each", existing_code="OIL-1")

    def csv_upload(self, **changes):
        values = {"record_type":"purchase-orders", "record_id":"77", "line_id":"88", "status":"draft",
            "created_at":timezone.now().isoformat(), "reviewed_at":"", "expected_delivery_date":"", "related_record_id":"",
            "party_name":"Exact Supplier", "location_name":"Main", "reason":"", "product_code":"OIL-1",
            "product_description":"Imported product description", "product_unit":"each", "product_unit_verified":"true", "quantity":"12.500",
            "quantity_received":"0.000", "restock_quantity":"", "unit_price_amount_no_currency_or_tax":"",
            "price_note":"No purchase order unit price is stored."}
        values.update(changes)
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader(); writer.writerow(values)
        return SimpleUploadedFile("purchase-orders.csv", stream.getvalue().encode(), content_type="text/csv")

    def test_commit_creates_draft_only_preserves_description_eta_and_is_idempotent(self):
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=self.csv_upload(expected_delivery_date="2026-12-31"))
        self.assertEqual(batch.errors, [])
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 0)
        batch, created = commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=batch.pk)
        self.assertTrue(created)
        order = PurchaseOrder.objects.get(organization=self.organization)
        self.assertEqual(order.status, PurchaseOrder.Status.DRAFT)
        self.assertEqual(order.expected_delivery_date.isoformat(),"2026-12-31")
        line = order.lines.get()
        self.assertEqual(line.quantity, Decimal("12.500"))
        self.assertEqual(line.quantity_received, Decimal("0.000"))
        self.assertEqual(line.description, "Imported product description")
        self.assertFalse(StockBalance.objects.filter(organization=self.organization, product=self.product).exists())
        from commerce.reporting import commercial_export_rows
        exported = next(iter(commercial_export_rows(self.organization, "purchase-orders")))
        self.assertEqual(exported[COMMERCIAL_EXPORT_COLUMNS.index("product_unit")], "each")
        self.assertEqual(exported[COMMERCIAL_EXPORT_COLUMNS.index("product_unit_verified")], "true")
        self.assertEqual(exported[COMMERCIAL_EXPORT_COLUMNS.index("expected_delivery_date")], "2026-12-31")
        batch, created = commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=batch.pk)
        self.assertFalse(created)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 1)

    def test_same_export_cannot_be_committed_from_a_second_batch(self):
        first_upload = self.csv_upload()
        payload = first_upload.read()
        first = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=SimpleUploadedFile("purchase-orders.csv", payload, content_type="text/csv"))
        commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=first.pk)
        second = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=SimpleUploadedFile("renamed.csv", payload, content_type="text/csv"))
        with self.assertRaisesRegex(PurchaseOrderImportError, "already imported"):
            commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=second.pk)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 1)

    def test_overlapping_export_cannot_duplicate_an_already_imported_source_order(self):
        first = stage_purchase_order_import(organization=self.organization, actor=self.user, uploaded_file=self.csv_upload())
        commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=first.pk)
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader()
        writer.writerow({"record_type":"purchase-orders", "record_id":"77", "line_id":"88", "status":"draft",
            "created_at":timezone.now().isoformat(), "party_name":"Exact Supplier", "location_name":"Main", "product_code":"OIL-1",
            "product_description":"Existing draft", "product_unit":"each", "product_unit_verified":"true", "quantity":"12.500", "quantity_received":"0"})
        writer.writerow({"record_type":"purchase-orders", "record_id":"78", "line_id":"89", "status":"draft",
            "created_at":timezone.now().isoformat(), "party_name":"Exact Supplier", "location_name":"Main", "product_code":"OIL-1",
            "product_description":"New draft", "product_unit":"each", "product_unit_verified":"true", "quantity":"2.000", "quantity_received":"0"})
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=SimpleUploadedFile("later-export.csv", stream.getvalue().encode()))
        with self.assertRaisesRegex(PurchaseOrderImportError, "already imported"):
            commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=batch.pk)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 1)

    def test_preview_does_not_resolve_code_attached_to_another_tenant_product(self):
        other = Organization.objects.create(name="Foreign product owner")
        foreign_owner = User.objects.create_user(username="foreign-product-owner", password="test-pass-12345")
        Membership.objects.create(user=foreign_owner, organization=other, role=Membership.Role.OWNER)
        foreign_category = Category.objects.create(organization=other, name="Foreign", code_prefix="FOR")
        foreign_product = create_product(organization=other, actor=foreign_owner, category=foreign_category,
            name="Foreign part", unit="each", existing_code="FOREIGN-1")
        ProductCode.objects.create(organization=self.organization, product=foreign_product, code="FOREIGN-1")
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=self.csv_upload(product_code="FOREIGN-1"))
        self.assertEqual(batch.documents, [])
        self.assertTrue(any("unavailable" in message for message in batch.errors))

    def test_rejects_received_purchase_order_and_legacy_export_without_units(self):
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=self.csv_upload(quantity_received="1.000"))
        self.assertTrue(any("zero received" in message for message in batch.errors))
        legacy = SimpleUploadedFile("legacy.csv", b"record_type,record_id\npurchase-orders,77\n", content_type="text/csv")
        with self.assertRaisesRegex(PurchaseOrderImportError, "product_unit"):
            stage_purchase_order_import(organization=self.organization, actor=self.user, uploaded_file=legacy)
        priced = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=self.csv_upload(unit_price_amount_no_currency_or_tax="2.50"))
        self.assertTrue(any("unit-price" in message for message in priced.errors))

    def test_expected_delivery_date_must_be_valid_and_consistent_across_document_lines(self):
        invalid = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=self.csv_upload(expected_delivery_date="2026-02-30"))
        self.assertTrue(any("YYYY-MM-DD" in message for message in invalid.errors))

        second_product = create_product(organization=self.organization, actor=self.user, category=self.category,
            name="Air filter description", unit="each", existing_code="AIR-2")
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader()
        writer.writerow({"record_type":"purchase-orders", "record_id":"88", "line_id":"1", "status":"draft",
            "created_at":timezone.now().isoformat(), "expected_delivery_date":"2026-12-31", "party_name":"Exact Supplier",
            "location_name":"Main", "product_code":"OIL-1", "product_description":"Oil filter description",
            "product_unit":"each", "product_unit_verified":"true", "quantity":"1", "quantity_received":"0"})
        writer.writerow({"record_type":"purchase-orders", "record_id":"88", "line_id":"2", "status":"draft",
            "created_at":timezone.now().isoformat(), "expected_delivery_date":"2027-01-02", "party_name":"Exact Supplier",
            "location_name":"Main", "product_code":"AIR-2", "product_description":"Air filter description",
            "product_unit":"each", "product_unit_verified":"true", "quantity":"1", "quantity_received":"0"})
        inconsistent = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=SimpleUploadedFile("inconsistent.csv", stream.getvalue().encode(), content_type="text/csv"))
        self.assertTrue(any("Header details differ" in message for message in inconsistent.errors))
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 0)

    def test_mixed_export_counts_and_excludes_non_draft_and_cross_tenant_batch_is_hidden(self):
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader()
        writer.writerow({"record_type":"purchase-orders", "record_id":"77", "line_id":"88", "status":"draft",
            "created_at":timezone.now().isoformat(), "party_name":"Exact Supplier", "location_name":"Main", "product_code":"OIL-1",
            "product_description":"Imported product description", "product_unit":"each", "product_unit_verified":"true", "quantity":"1", "quantity_received":"0"})
        writer.writerow({"record_type":"purchase-orders", "record_id":"78", "line_id":"89", "status":"approved",
            "created_at":"2026-01-01", "party_name":"Exact Supplier", "location_name":"Main", "product_code":"OIL-1",
            "product_description":"Imported product description", "product_unit":"each", "quantity":"1", "quantity_received":"0"})
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user, uploaded_file=SimpleUploadedFile("mixed.csv", stream.getvalue().encode()))
        self.assertEqual(batch.excluded_documents, 1)
        self.assertEqual(len(batch.documents), 1)
        other = Organization.objects.create(name="Other tenant")
        with self.assertRaisesRegex(PurchaseOrderImportError, "active catalog manager"):
            commit_purchase_order_import(organization=other, actor=self.user, batch_id=batch.pk)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 0)

    def test_commit_rechecks_unit_and_rolls_back_all_created_orders(self):
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user, uploaded_file=self.csv_upload())
        self.product.unit = "box"
        self.product.save(update_fields=("unit",))
        with self.assertRaisesRegex(PurchaseOrderImportError, "unit changed"):
            commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=batch.pk)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 0)

    def test_late_second_document_unit_change_rolls_back_first_draft(self):
        second = create_product(organization=self.organization, actor=self.user, category=self.category,
            name="Second part", unit="each", existing_code="PART-2")
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader()
        for record_id, line_id, code, description in (("77", "88", "OIL-1", "First"), ("78", "89", "PART-2", "Second")):
            writer.writerow({"record_type":"purchase-orders", "record_id":record_id, "line_id":line_id, "status":"draft",
                "created_at":timezone.now().isoformat(), "party_name":"Exact Supplier", "location_name":"Main", "product_code":code,
                "product_description":description, "product_unit":"each", "product_unit_verified":"true", "quantity":"1", "quantity_received":"0"})
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=SimpleUploadedFile("two-orders.csv", stream.getvalue().encode()))
        self.assertEqual(len(batch.documents), 2)
        second.unit = "case"
        second.save(update_fields=("unit",))
        with self.assertRaisesRegex(PurchaseOrderImportError, "unit changed"):
            commit_purchase_order_import(organization=self.organization, actor=self.user, batch_id=batch.pk)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 0)

    def test_export_marks_po_unit_unverifiable_after_product_was_edited(self):
        from commerce.services import create_purchase_order
        create_purchase_order(organization=self.organization, actor=self.user, supplier=self.supplier,
            location=self.location, lines=[(self.product.pk, "2")])
        self.product.name = "Edited after source PO"
        self.product.save()
        from commerce.reporting import commercial_export_rows
        row = next(iter(commercial_export_rows(self.organization, "purchase-orders")))
        self.assertEqual(row[COMMERCIAL_EXPORT_COLUMNS.index("product_unit_verified")], "false")
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(COMMERCIAL_EXPORT_COLUMNS)
        writer.writerow(row)
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user,
            uploaded_file=SimpleUploadedFile("unverifiable.csv", stream.getvalue().encode()))
        self.assertTrue(any("unit history is unverifiable" in error for error in batch.errors))
        self.assertEqual(batch.documents, [])

    def test_expected_delivery_date_export_column_is_blank_for_sales_orders(self):
        from commerce.reporting import commercial_export_rows
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Local customer")
        order=SalesOrder.objects.create(organization=self.organization,customer=customer,location=self.location,created_by=self.user)
        SalesOrderLine.objects.create(order=order,product=self.product,quantity="1",unit_price="12.00")
        row=next(iter(commercial_export_rows(self.organization,"orders")))
        self.assertEqual(row[COMMERCIAL_EXPORT_COLUMNS.index("expected_delivery_date")],"")

    def test_other_tenant_cannot_view_or_commit_import_batch(self):
        self.client.force_login(self.user)
        batch = stage_purchase_order_import(organization=self.organization, actor=self.user, uploaded_file=self.csv_upload())
        other_user = User.objects.create_user(username="other-po-owner", password="test-pass-12345")
        other = Organization.objects.create(name="Private other workspace")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("purchase_order_import_detail", args=(batch.pk,))).status_code, 404)
        self.assertEqual(self.client.post(reverse("purchase_order_import_commit", args=(batch.pk,))).status_code, 404)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.organization).count(), 0)

class ProductImportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="owner", password="test-pass-12345")
        self.organization = Organization.objects.create(name="Alpha")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        Category.objects.create(organization=self.organization, name="Filters", code_prefix="FIL")
        StockLocation.objects.create(organization=self.organization, name="Main", code="MAIN")
        self.client.force_login(self.user)

    def upload_csv(self, text, filename="stock.csv"):
        upload = SimpleUploadedFile(filename, text.encode("utf-8"), content_type="text/csv")
        return self.client.post(reverse("import_upload"), {"file": upload})

    def test_existing_product_opening_stock_import_rejects_a_stale_unit(self):
        category=Category.objects.get(organization=self.organization,name="Filters")
        existing=create_product(organization=self.organization,actor=self.user,category=category,name="Existing",existing_code="UNIT-REF",unit="case")
        self.upload_csv("product_name,category,stock_code,location_code,quantity,unit\nImported,Filters,UNIT-REF,MAIN,2,each\n")
        batch=ImportBatch.objects.get(organization=self.organization); row=batch.rows.get()
        self.client.post(reverse("import_use_existing",args=(batch.pk,row.pk)))
        response=self.client.post(reverse("import_commit",args=(batch.pk,)))
        self.assertEqual(response.status_code,302)
        self.assertContains(self.client.get(response.url),"matched product&#x27;s unit changed")
        self.assertFalse(StockTransaction.objects.filter(organization=self.organization).exists())
        self.assertFalse(StockBalance.objects.filter(product=existing).exists())

    def test_data_portability_page_links_available_tenant_exports_and_states_gaps(self):
        response=self.client.get(reverse("import_upload"))
        self.assertEqual(response.status_code,200)
        for name in ("export_products","movement_export","customer_export","supplier_export","operations_report_export"):
            self.assertContains(response,reverse(name))
        for name in ("quote_export","order_export","purchase_order_export","sales_return_export"):
            self.assertContains(response,reverse(name))
        self.assertContains(response,reverse("member_data_export"))
        self.assertContains(response,"Saved quote and sales-order amounts have no configured currency or tax meaning.")
        Membership.objects.filter(organization=self.organization,user=self.user).update(role=Membership.Role.MANAGER)
        self.assertNotContains(self.client.get(reverse("import_upload")),reverse("member_data_export"))

    def test_csv_preview_then_commit_imports_product_and_opening_stock_once(self):
        response = self.upload_csv("product_name,category,stock_code,alternate_codes,location_code,quantity,unit\nOil Filter,Filters,,FIL-8921|OL-4420,MAIN,12,each\n")
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(organization=self.organization)
        self.assertEqual(batch.status, ImportBatch.Status.PREVIEW)
        self.assertFalse(Product.objects.exists())
        self.assertEqual(batch.rows.get().errors, [])
        response = self.client.post(reverse("import_commit", args=(batch.pk,)))
        self.assertEqual(response.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.COMPLETED)
        product = Product.objects.get(organization=self.organization)
        self.assertEqual(product.primary_code, "FILOF01")
        self.assertSetEqual(set(product.codes.values_list("code", flat=True)), {"FILOF01", "FIL-8921", "OL-4420"})
        self.assertEqual(StockBalance.objects.get(product=product).on_hand, Decimal("12.000"))
        self.assertEqual(StockTransaction.objects.filter(organization=self.organization).count(), 1)
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        self.assertEqual(Product.objects.filter(organization=self.organization).count(), 1)
        self.assertEqual(StockTransaction.objects.filter(organization=self.organization).count(), 1)

    def test_product_migration_preview_and_commit_supports_more_than_500_rows_with_a_bounded_limit(self):
        rows=["product_name,category"]+[f"Migrated item {index:04d},Filters" for index in range(501)]
        response=self.upload_csv("\n".join(rows)+"\n")
        self.assertEqual(response.status_code,302)
        batch=ImportBatch.objects.get(organization=self.organization)
        self.assertEqual(batch.rows.count(),501)
        self.assertFalse(batch.rows.exclude(errors=[]).exists())
        response=self.client.post(reverse("import_commit",args=(batch.pk,)))
        self.assertEqual(response.status_code,302)
        self.assertEqual(Product.objects.filter(organization=self.organization).count(),501)
        too_many="product_name,category\n"+"".join(f"Over limit {index:04d},Filters\n" for index in range(5001))
        response=self.upload_csv(too_many)
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"at most 5000 data rows")
        self.assertEqual(ImportBatch.objects.filter(organization=self.organization).count(),1)

    def test_explicit_existing_code_resolution_adds_multi_location_stock_without_changing_product(self):
        category = Category.objects.get(organization=self.organization, name="Filters")
        existing = create_product(organization=self.organization, actor=self.user, category=category,
            name="Current catalogue name", existing_code="EXIST1", alternate_codes=["OLD-REF"])
        branch = StockLocation.objects.create(organization=self.organization, name="Branch", code="BRANCH")
        self.upload_csv("product_name,category,stock_code,location_code,quantity\nImported name,Filters,EXIST1,MAIN,2\nImported name,Filters,EXIST1,BRANCH,3\n")
        batch = ImportBatch.objects.get(organization=self.organization)
        rows = list(batch.rows.order_by("row_number"))
        self.assertTrue(rows[0].errors)
        self.assertEqual(rows[0].data["matched_product"]["id"], existing.pk)
        response = self.client.post(reverse("import_use_existing", args=(batch.pk, rows[0].pk)))
        self.assertEqual(response.status_code, 302)
        for row in rows:
            row.refresh_from_db()
            self.assertEqual(row.errors, [])
            self.assertEqual(row.data["resolution"], "existing_opening_stock")
        self.client.post(reverse("import_revalidate",args=(batch.pk,)))
        for row in rows:
            row.refresh_from_db()
            self.assertEqual(row.errors, [])
            self.assertEqual(row.data["resolution"], "existing_opening_stock")
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        existing.refresh_from_db()
        self.assertEqual(existing.name, "Current catalogue name")
        self.assertEqual(set(existing.codes.values_list("code", flat=True)), {"EXIST1", "OLD-REF"})
        balances = {item.location.code: item.on_hand for item in StockBalance.objects.filter(product=existing).select_related("location")}
        self.assertEqual(balances, {"MAIN": Decimal("2.000"), "BRANCH": Decimal("3.000")})
        self.assertEqual(Product.objects.filter(organization=self.organization).count(), 1)
        self.assertEqual(StockTransaction.objects.filter(organization=self.organization).count(), 2)

    def test_existing_code_resolution_rejects_archived_or_changed_match_atomically(self):
        category = Category.objects.get(organization=self.organization, name="Filters")
        existing = create_product(organization=self.organization, actor=self.user, category=category, name="Existing", existing_code="EXIST2")
        self.upload_csv("product_name,category,stock_code,location_code,quantity\nImported,Filters,EXIST2,MAIN,4\n")
        batch = ImportBatch.objects.get(organization=self.organization)
        row = batch.rows.get()
        existing.is_archived = True
        existing.save(update_fields=("is_archived",))
        self.client.post(reverse("import_use_existing", args=(batch.pk, row.pk)))
        self.assertEqual(batch.rows.get().data["resolution"], "create")
        existing.is_archived = False
        existing.save(update_fields=("is_archived",))
        self.client.post(reverse("import_use_existing", args=(batch.pk, row.pk)))
        code = existing.codes.get(is_primary=True)
        code.code = "REPLACED2"
        code.save(update_fields=("code",))
        response = self.client.post(reverse("import_commit", args=(batch.pk,)))
        self.assertEqual(response.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PREVIEW)
        self.assertFalse(StockBalance.objects.filter(product=existing).exists())

    def test_editing_catalogue_details_clears_existing_product_import_resolution(self):
        category=Category.objects.get(organization=self.organization,name="Filters")
        existing=create_product(organization=self.organization,actor=self.user,category=category,
            name="Current catalogue name",existing_code="EDITEX1")
        self.upload_csv("product_name,category,stock_code,location_code,quantity\nImported,Filters,EDITEX1,MAIN,2\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        self.client.post(reverse("import_use_existing",args=(batch.pk,row.pk)))
        row.refresh_from_db()
        payload={"product_name":"Changed imported name","category":"Filters","stock_code":"EDITEX1",
            "alternate_codes":"","location_code":"MAIN","quantity":"2","unit":"each",
            "description":"","is_archived":"false"}
        self.client.post(reverse("import_row_edit",args=(batch.pk,row.pk)),payload)
        row.refresh_from_db()
        self.assertEqual(row.data["resolution"],"create")
        self.assertTrue(any("Stock code EDITEX1 is already used" in error for error in row.errors))
        self.assertFalse(StockBalance.objects.filter(product=existing).exists())

    def test_existing_alternate_code_match_and_tenant_role_guards(self):
        category = Category.objects.get(organization=self.organization, name="Filters")
        existing = create_product(organization=self.organization, actor=self.user, category=category,
            name="Existing supplier item", existing_code="CANON1", alternate_codes=["SUPPLIER1"])
        self.upload_csv("product_name,category,stock_code,location_code,quantity\nImported,Filters,SUPPLIER1,MAIN,2\n")
        batch = ImportBatch.objects.get(organization=self.organization)
        row = batch.rows.get()
        self.assertEqual(row.data["matched_product"]["id"], existing.pk)
        Membership.objects.filter(organization=self.organization, user=self.user).update(role=Membership.Role.READ_ONLY)
        with self.assertRaisesMessage(ImportValidationError, "active catalog manager"):
            use_existing_import_product(organization=self.organization, actor=self.user, batch_id=batch.pk, row_id=row.pk)
        Membership.objects.filter(organization=self.organization, user=self.user).update(role=Membership.Role.OWNER)
        other = Organization.objects.create(name="Other tenant")
        other_user = User.objects.create_user(username="other-import-reuse", password="test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        with self.assertRaisesMessage(ImportValidationError, "not found"):
            use_existing_import_product(organization=other, actor=other_user, batch_id=batch.pk, row_id=row.pk)
        use_existing_import_product(organization=self.organization, actor=self.user, batch_id=batch.pk, row_id=row.pk)
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        self.assertEqual(StockBalance.objects.get(product=existing).on_hand, Decimal("2.000"))
        self.assertEqual(set(existing.codes.values_list("code", flat=True)), {"CANON1", "SUPPLIER1"})

    def test_custom_column_mapping_imports_renamed_headers(self):
        upload=SimpleUploadedFile("custom.csv",b"Item Desc,Product Group,Internal SKU,Warehouse,Qty\nOil Filter,Filters,FILTER-9,MAIN,6\n",content_type="text/csv")
        response=self.client.post(reverse("import_upload"),{
            "file":upload,"source_product_name":"Item Desc","source_category":"product group",
            "source_stock_code":"Internal SKU","source_location_code":"Warehouse","source_quantity":"Qty",
        })
        self.assertEqual(response.status_code,302, response.context["form"].errors if response.context else response.content[:500])
        batch=ImportBatch.objects.get(organization=self.organization)
        self.assertEqual(batch.rows.get().errors,[])
        self.client.post(reverse("import_commit",args=(batch.pk,)))
        product=Product.objects.get(organization=self.organization)
        self.assertEqual(product.name,"Oil Filter")
        self.assertEqual(product.primary_code,"FILTER-9")
        self.assertEqual(StockBalance.objects.get(product=product).on_hand,Decimal("6.000"))

    def test_missing_category_and_location_setup_can_be_prefilled_then_revalidated(self):
        self.upload_csv("product_name,category,stock_code,location_code,quantity\nOil Filter,Small Parts,SMALL1,NEW1,4\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        self.assertTrue(row.data["needs_category_setup"])
        self.assertTrue(row.data["needs_location_setup"])
        detail=self.client.get(reverse("import_detail",args=(batch.pk,)))
        self.assertContains(detail,"Create category")
        self.assertContains(detail,"Set up location NEW1")
        self.assertContains(detail,reverse("import_revalidate",args=(batch.pk,)))
        category_page=self.client.get(reverse("category_create"),{"name":"Small Parts"})
        self.assertEqual(category_page.context["form"].initial["name"],"Small Parts")
        location_page=self.client.get(reverse("location_create"),{"code":"NEW1"})
        self.assertEqual(location_page.context["form"].initial,{"name":"NEW1","code":"NEW1"})
        self.client.post(reverse("category_create"),{"name":"Small Parts","code_prefix":"SMA"})
        self.client.post(reverse("location_create"),{"name":"New Depot","code":"NEW1"})
        response=self.client.post(reverse("import_revalidate",args=(batch.pk,)))
        self.assertEqual(response.status_code,302)
        row.refresh_from_db()
        self.assertEqual(row.errors,[])
        self.client.post(reverse("import_commit",args=(batch.pk,)))
        product=Product.objects.get(organization=self.organization,name="Oil Filter")
        self.assertEqual(StockBalance.objects.get(product=product).on_hand,Decimal("4.000"))

    def test_custom_column_mapping_rejects_missing_or_reused_source_headers(self):
        upload=SimpleUploadedFile("custom.csv",b"Item Desc,Product Group\nOil Filter,Filters\n",content_type="text/csv")
        response=self.client.post(reverse("import_upload"),{
            "file":upload,"source_product_name":"Item Desc","source_category":"Item Desc",
        })
        self.assertEqual(response.status_code,200)
        self.assertIn("only one product field",str(response.context["form"].errors))
        self.assertFalse(ImportBatch.objects.filter(organization=self.organization).exists())
        upload=SimpleUploadedFile("custom.csv",b"Item Desc,Product Group\nOil Filter,Filters\n",content_type="text/csv")
        response=self.client.post(reverse("import_upload"),{
            "file":upload,"source_product_name":"Product name (missing)","source_category":"Product Group",
        })
        self.assertEqual(response.status_code,200)
        self.assertIn("was not found",str(response.context["form"].errors))

    def test_custom_mapping_cannot_reuse_a_standard_alias_column(self):
        upload=SimpleUploadedFile("custom.csv",b"Product name,Stock Code,Category\nOil Filter,FILTER9,Filters\n",content_type="text/csv")
        response=self.client.post(reverse("import_upload"),{
            "file":upload,"source_product_name":"Stock Code","source_category":"Category",
        })
        self.assertEqual(response.status_code,200)
        self.assertIn("only one product field",str(response.context["form"].errors))
        self.assertFalse(ImportBatch.objects.filter(organization=self.organization).exists())

    def test_import_rejects_nonempty_data_without_a_header(self):
        for text in (
            "product_name,category,\nOil Filter,Filters,12\n",
            "product_name,category\nOil Filter,Filters,12\n",
            "product_name,name,category\nOil Filter,Alias,Filters\n",
        ):
            response=self.upload_csv(text)
            self.assertEqual(response.status_code,200)
            self.assertTrue(response.context["form"].errors)
            self.assertFalse(ImportBatch.objects.filter(organization=self.organization).exists())
        response=self.upload_csv("product_name,category,\nOil Filter,Filters,   \n")
        self.assertEqual(response.status_code,302)
        self.assertEqual(ImportBatch.objects.get(organization=self.organization).rows.get().errors,[])

    def test_invalid_row_prevents_all_or_nothing_commit(self):
        response = self.upload_csv("product_name,category,stock_code,quantity\nOil Filter,Missing,,3\n")
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(organization=self.organization)
        self.assertTrue(batch.rows.get().errors)
        response = self.client.post(reverse("import_commit", args=(batch.pk,)))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ImportBatch.objects.get(pk=batch.pk).status, ImportBatch.Status.PREVIEW)
        self.assertFalse(Product.objects.exists())

    def test_preview_row_can_be_corrected_revalidated_and_committed(self):
        response=self.upload_csv("product_name,category,stock_code,location_code,quantity\nOil Filter,Unknown,FILTER1,MAIN,4\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        self.assertTrue(row.errors)
        response=self.client.post(reverse("import_row_edit",args=(batch.pk,row.pk)),{
            "product_name":"Oil Filter","category":"Filters","stock_code":"FILTER1",
            "alternate_codes":"","unit":"each","description":"","is_archived":"false",
            "location_code":"MAIN","quantity":"4",
        })
        self.assertEqual(response.status_code,302)
        row.refresh_from_db()
        self.assertEqual(row.errors,[])
        self.assertEqual(row.data["category_name"],"Filters")
        self.client.post(reverse("import_commit",args=(batch.pk,)))
        self.assertEqual(ImportBatch.objects.get(pk=batch.pk).status,ImportBatch.Status.COMPLETED)
        product=Product.objects.get(organization=self.organization)
        self.assertEqual(StockBalance.objects.get(product=product).on_hand,Decimal("4.000"))

    def test_correction_does_not_clear_unrelated_overlength_error(self):
        long_name="X"*201
        self.upload_csv(f"product_name,category\n{long_name},Missing\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        self.assertTrue(any("Product name" in error for error in row.errors))
        payload={"product_name":long_name,"category":"Filters","stock_code":"","alternate_codes":"",
                 "unit":"each","description":"","is_archived":"false","location_code":"","quantity":"0"}
        self.client.post(reverse("import_row_edit",args=(batch.pk,row.pk)),payload)
        row.refresh_from_db()
        self.assertTrue(any("Product name" in error for error in row.errors))
        payload["product_name"]=long_name[:200]
        self.client.post(reverse("import_row_edit",args=(batch.pk,row.pk)),payload)
        row.refresh_from_db()
        self.assertEqual(row.errors,[])
        self.assertEqual(row.data["product_name"],long_name[:200])

    def test_correction_preserves_archived_alias_values(self):
        self.upload_csv("product_name,category,is_archived\nOld Filter,Filters,yes\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        url=reverse("import_row_edit",args=(batch.pk,row.pk))
        response=self.client.get(url)
        self.assertEqual(response.context["form"].initial["is_archived"],"true")
        self.client.post(url,{"product_name":"Old Filter","category":"Filters","stock_code":"","alternate_codes":"",
            "unit":"each","description":"","is_archived":"true","location_code":"","quantity":"0"})
        self.client.post(reverse("import_commit",args=(batch.pk,)))
        self.assertTrue(Product.objects.get(organization=self.organization).is_archived)

    def test_legacy_invalid_preview_requires_fresh_upload_for_safe_correction(self):
        self.upload_csv("product_name,category\nOil Filter,Missing\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        row.data.pop("raw_values")
        row.save(update_fields=("data",))
        with self.assertRaisesMessage(ImportValidationError,"cannot be corrected safely"):
            correct_import_row(organization=self.organization,actor=self.user,batch_id=batch.pk,row_id=row.pk,values={"category":"Filters"})

    def test_row_correction_is_tenant_and_status_scoped(self):
        self.upload_csv("product_name,category\nOil Filter,Filters\n")
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        other=Organization.objects.create(name="Other tenant")
        other_user=User.objects.create_user(username="import-other",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("import_row_edit",args=(batch.pk,row.pk))).status_code,404)
        self.client.force_login(self.user)
        self.client.post(reverse("import_commit",args=(batch.pk,)))
        response=self.client.post(reverse("import_row_edit",args=(batch.pk,row.pk)),{
            "product_name":"Changed","category":"Filters","stock_code":"","alternate_codes":"",
            "unit":"each","description":"","is_archived":"false","location_code":"","quantity":"0",
        })
        self.assertContains(response,"Completed imports cannot be changed.")

    def test_xlsx_preview_and_tenant_scoped_batch_access(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["Product Name", "Category", "Stock Code", "Location Code", "Quantity"])
        sheet.append(["Oil Filter", "Filters", "XLSX1", "MAIN", 2])
        content = io.BytesIO()
        workbook.save(content)
        upload = SimpleUploadedFile("opening.xlsx", content.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response = self.client.post(reverse("import_upload"), {"file": upload})
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(organization=self.organization)
        other = Organization.objects.create(name="Other")
        other_user = User.objects.create_user(username="other", password="test-pass-12345")
        Membership.objects.create(user=other_user, organization=other, role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        response = self.client.get(reverse("import_detail", args=(batch.pk,)), HTTP_HOST="localhost")
        self.assertEqual(response.status_code, 404)
        self.client.force_login(self.user)
        response = self.client.get(reverse("import_detail", args=(batch.pk,)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(batch.organization_id, self.organization.id)
        self.assertNotEqual(batch.organization_id, other.id)

    def test_export_is_tenant_scoped_and_neutralizes_spreadsheet_formulas(self):
        from commerce.models import Party, SupplierProductCode
        category=Category.objects.get(organization=self.organization,name="Filters")
        product=create_product(organization=self.organization,actor=self.user,category=category,name="Supplier part",existing_code="EXPORT1")
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Supplier A")
        SupplierProductCode.objects.create(organization=self.organization,supplier=supplier,product=product,code="VENDOR-42")
        self.assertEqual(csv_safe(" =HYPERLINK(\"https://bad\")"), "' =HYPERLINK(\"https://bad\")")
        response = self.client.get(reverse("export_products"))
        body = b"".join(response.streaming_content).decode("utf-8")
        self.assertIn("product_name,category", body)
        row=next(item for item in csv.DictReader(io.StringIO(body)) if item["stock_code"]=="EXPORT1")
        self.assertEqual(json.loads(row["supplier_codes"]),[{"supplier":"Supplier A","code":"VENDOR-42"}])
        self.assertNotIn("Other Tenant Item", body)

    def test_supplier_codes_round_trip_export_to_new_products_with_multi_location_rows(self):
        from commerce.models import Party, SupplierProductCode
        category = Category.objects.get(organization=self.organization, name="Filters")
        supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Round Trip Supplier")
        product = create_product(organization=self.organization, actor=self.user, category=category,
            name="Supplier round trip", existing_code="ROUNDTRIP1", alternate_codes=["OLDROUND1"])
        SupplierProductCode.objects.create(organization=self.organization, supplier=supplier, product=product, code="VENDOR-ROUND1")
        branch = StockLocation.objects.create(organization=self.organization, name="Branch", code="BRANCH")
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=product.pk, kind="receive",
            changes=[(StockLocation.objects.get(organization=self.organization, code="MAIN"), Decimal("3"))], reason="Opening", idempotency_key=uuid.uuid4())
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=product.pk, kind="receive",
            changes=[(branch, Decimal("5"))], reason="Opening", idempotency_key=uuid.uuid4())
        exported = self.client.get(reverse("export_products"))
        target = Organization.objects.create(name="Round Trip Target")
        target_user = User.objects.create_user(username="roundtrip", password="test-pass-12345")
        Membership.objects.create(user=target_user, organization=target, role=Membership.Role.OWNER)
        Category.objects.create(organization=target, name="Filters", code_prefix="FIL")
        StockLocation.objects.create(organization=target, name="Main", code="MAIN")
        StockLocation.objects.create(organization=target, name="Branch", code="BRANCH")
        Party.objects.create(organization=target, kind=Party.Kind.SUPPLIER, name="Round Trip Supplier")
        self.client.force_login(target_user)
        response = self.client.post(reverse("import_upload"), {"file": SimpleUploadedFile("export.csv", b"".join(exported.streaming_content))})
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(organization=target)
        self.assertEqual(list(batch.rows.values_list("errors", flat=True)), [[], []])
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        imported = Product.objects.get(organization=target, name="Supplier round trip")
        refs = imported.supplier_codes.select_related("supplier")
        self.assertEqual(list(refs.values_list("supplier__name", "code")), [("Round Trip Supplier", "VENDOR-ROUND1")])
        self.assertEqual(set(imported.codes.values_list("code", flat=True)), {"ROUNDTRIP1", "OLDROUND1"})
        self.assertEqual(set(imported.balances.select_related("location").values_list("location__code", "on_hand")),
            {("MAIN", Decimal("3.000")), ("BRANCH", Decimal("5.000"))})

    def test_supplier_code_json_validation_rejects_malformed_unknown_tenant_and_duplicates(self):
        from commerce.models import Party
        supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Local Supplier")
        other = Organization.objects.create(name="Foreign Supplier Org")
        Party.objects.create(organization=other, kind=Party.Kind.SUPPLIER, name="Foreign Supplier")
        rows = [
            ("malformed", "not-json", "Supplier codes must be a JSON array"),
            ("shape", '[{"supplier":"Local Supplier","code":"A","extra":1}]', "Supplier codes must be a JSON array"),
            ("unknown", '[{"supplier":"Foreign Supplier","code":"FOREIGN-1"}]', "Active supplier 'Foreign Supplier' was not found"),
            ("duplicate", '[{"supplier":"Local Supplier","code":"LOCAL-1"},{"supplier":"Local Supplier","code":"LOCAL-1"}]', "Supplier code LOCAL-1 is repeated"),
            ("bad-code", '[{"supplier":"Local Supplier","code":"??BAD"}]', "Supplier code for Local Supplier"),
        ]
        for stock_code, supplier_json, expected in rows:
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow(("product_name", "category", "stock_code", "supplier_codes"))
            writer.writerow(("Item", "Filters", stock_code, supplier_json))
            self.upload_csv(buffer.getvalue())
            batch = ImportBatch.objects.filter(organization=self.organization).latest("created_at")
            self.assertTrue(any(expected in error for error in batch.rows.get().errors), (stock_code, batch.rows.get().errors))
            batch.delete()

    def test_supplier_code_column_supports_exact_custom_mapping(self):
        from commerce.models import Party
        supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Mapped Supplier")
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(("product_name", "category", "stock_code", "Vendor References"))
        writer.writerow(("Mapped item", "Filters", "MAPPED01", json.dumps([{"supplier": "Mapped Supplier", "code": "MAPPED-V1"}])))
        upload = SimpleUploadedFile("custom.csv", buffer.getvalue().encode(), content_type="text/csv")
        response = self.client.post(reverse("import_upload"), {"file": upload, "source_supplier_codes": "Vendor References"})
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(organization=self.organization)
        row = batch.rows.get()
        self.assertEqual(row.errors, [])
        self.assertEqual(row.data["supplier_codes"], [{"supplier_id": supplier.pk, "supplier_name": "Mapped Supplier", "code": "MAPPED-V1"}])
        self.client.post(reverse("import_revalidate", args=(batch.pk,)))
        row.refresh_from_db()
        self.assertEqual(row.errors, [])
        self.assertEqual(row.data["supplier_codes"][0]["code"], "MAPPED-V1")
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        imported = Product.objects.get(organization=self.organization, name="Mapped item")
        self.assertEqual(list(imported.supplier_codes.values_list("supplier_id", "code")), [(supplier.pk, "MAPPED-V1")])

    def test_supplier_code_cannot_be_assigned_to_two_imported_products(self):
        from commerce.models import Party
        Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Shared Code Supplier")
        refs = json.dumps([{"supplier": "Shared Code Supplier", "code": "SHARED-V1"}])
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(("product_name", "category", "stock_code", "supplier_codes"))
        writer.writerow(("First item", "Filters", "FIRST001", refs))
        writer.writerow(("Second item", "Filters", "SECOND01", refs))
        self.upload_csv(buffer.getvalue())
        rows = list(ImportBatch.objects.get(organization=self.organization).rows.order_by("row_number"))
        self.assertEqual(rows[0].errors, [])
        self.assertTrue(any("another product row" in error for error in rows[1].errors))

    def test_supplier_code_import_requires_active_existing_local_supplier_and_ignores_existing_product_resolution(self):
        from commerce.models import Party, SupplierProductCode
        category = Category.objects.get(organization=self.organization, name="Filters")
        existing = create_product(organization=self.organization, actor=self.user, category=category, name="Existing supplier ref", existing_code="SUPREF01")
        supplier = Party.objects.create(organization=self.organization, kind=Party.Kind.SUPPLIER, name="Existing Supplier")
        SupplierProductCode.objects.create(organization=self.organization, supplier=supplier, product=existing, code="EXIST-VENDOR")
        self.upload_csv('product_name,category,stock_code,supplier_codes,location_code,quantity\nChanged,Filters,SUPREF01,"[{""supplier"":""Existing Supplier"",""code"":""NEW-VENDOR""}]",MAIN,2\n')
        batch = ImportBatch.objects.get(organization=self.organization)
        row = batch.rows.get()
        self.assertTrue(row.errors)
        self.client.post(reverse("import_use_existing", args=(batch.pk, row.pk)))
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        existing.refresh_from_db()
        self.assertEqual(existing.name, "Existing supplier ref")
        self.assertEqual(list(existing.supplier_codes.values_list("code", flat=True)), ["EXIST-VENDOR"])
        self.assertContains(self.client.get(reverse("import_detail", args=(batch.pk,))), "Supplier references in this row are ignored")

    def test_explicit_existing_product_resolution_can_add_supplier_codes_and_opening_stock(self):
        from commerce.models import Party, SupplierProductCode
        category=Category.objects.get(organization=self.organization,name="Filters")
        existing=create_product(organization=self.organization,actor=self.user,category=category,name="Current item",existing_code="EXISTMAP1")
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Map supplier")
        SupplierProductCode.objects.create(organization=self.organization,supplier=supplier,product=existing,code="OLD-MAP")
        self.upload_csv('product_name,category,stock_code,supplier_codes,location_code,quantity\nImported name,Filters,EXISTMAP1,"[{""supplier"":""Map supplier"",""code"":""NEW-MAP""}]",MAIN,3\n')
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        self.assertEqual(row.errors,["Stock code EXISTMAP1 is already used; review it instead of merging products."])
        self.assertContains(self.client.get(reverse("import_detail",args=(batch.pk,))),"Use existing product and add supplier references")
        response=self.client.post(reverse("import_use_existing",args=(batch.pk,row.pk)),{"apply_supplier_codes":"1"})
        self.assertEqual(response.status_code,302)
        row.refresh_from_db()
        self.assertEqual(row.data["resolution"],"existing_opening_stock_and_supplier_codes")
        self.assertFalse(row.errors)
        self.assertEqual(set(existing.supplier_codes.values_list("code",flat=True)),{"OLD-MAP"})
        self.client.post(reverse("import_revalidate",args=(batch.pk,)))
        row.refresh_from_db()
        self.assertEqual(row.data["resolution"],"existing_opening_stock_and_supplier_codes")
        self.assertFalse(row.errors)
        detail=self.client.get(reverse("import_detail",args=(batch.pk,)))
        self.assertContains(detail,"Opening stock and the listed supplier references will be added")
        self.assertNotContains(detail,"<span class=\"tag\">Ready</span>",html=True)
        response=self.client.post(reverse("import_commit",args=(batch.pk,)))
        self.assertEqual(response.status_code,302)
        existing.refresh_from_db()
        self.assertEqual(existing.name,"Current item")
        self.assertEqual(set(existing.codes.values_list("code",flat=True)),{"EXISTMAP1"})
        self.assertEqual(set(existing.supplier_codes.values_list("code",flat=True)),{"OLD-MAP","NEW-MAP"})
        self.assertEqual(StockBalance.objects.get(product=existing).on_hand,Decimal("3.000"))

    def test_existing_supplier_code_application_rejects_other_validation_errors(self):
        category=Category.objects.get(organization=self.organization,name="Filters")
        existing=create_product(organization=self.organization,actor=self.user,category=category,name="Current item",existing_code="EXISTMAP2")
        self.upload_csv('product_name,category,stock_code,supplier_codes,location_code,quantity\nImported name,Filters,EXISTMAP2,"[{""supplier"":""Unknown supplier"",""code"":""NEW-MAP""}]",MAIN,3\n')
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.get()
        response=self.client.post(reverse("import_use_existing",args=(batch.pk,row.pk)),{"apply_supplier_codes":"1"})
        self.assertEqual(response.status_code,302)
        row.refresh_from_db()
        self.assertEqual(row.data["resolution"],"create")
        self.assertTrue(row.errors)
        self.assertFalse(existing.supplier_codes.exists())
        self.assertFalse(StockBalance.objects.filter(product=existing).exists())

    def test_existing_supplier_code_commit_race_rolls_back_opening_stock_atomically(self):
        from commerce.models import Party, SupplierProductCode
        category=Category.objects.get(organization=self.organization,name="Filters")
        existing=create_product(organization=self.organization,actor=self.user,category=category,name="Matched item",existing_code="EXISTMAP3")
        other=create_product(organization=self.organization,actor=self.user,category=category,name="Other item",existing_code="OTHERMAP3")
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Race supplier")
        self.upload_csv('product_name,category,stock_code,supplier_codes,location_code,quantity\nNew product,Filters,NEWMAP3,,MAIN,2\nImported name,Filters,EXISTMAP3,"[{""supplier"":""Race supplier"",""code"":""RACE-MAP""}]",MAIN,3\n')
        batch=ImportBatch.objects.get(organization=self.organization)
        row=batch.rows.order_by("row_number").last()
        self.client.post(reverse("import_use_existing",args=(batch.pk,row.pk)),{"apply_supplier_codes":"1"})
        row.refresh_from_db()
        self.assertFalse(row.errors)
        SupplierProductCode.objects.create(organization=self.organization,supplier=supplier,product=other,code="RACE-MAP")
        response=self.client.post(reverse("import_commit",args=(batch.pk,)))
        self.assertEqual(response.status_code,302)
        batch.refresh_from_db()
        self.assertEqual(batch.status,ImportBatch.Status.PREVIEW)
        self.assertFalse(StockBalance.objects.filter(product=existing).exists())
        self.assertFalse(ProductCode.objects.filter(organization=self.organization,code="NEWMAP3").exists())
        self.assertFalse(StockBalance.objects.filter(organization=self.organization).exists())
        self.assertEqual(list(existing.supplier_codes.values_list("code",flat=True)),[])

    def test_multi_location_export_round_trips_as_one_product(self):
        category = Category.objects.get(organization=self.organization, name="Filters")
        product = create_product(
            organization=self.organization, actor=self.user, category=category, name="Oil Filter", alternate_codes=["SUP-88"],
        )
        main = StockLocation.objects.get(organization=self.organization, code="MAIN")
        branch = StockLocation.objects.create(organization=self.organization, name="Branch", code="BRANCH")
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=product.pk, kind="receive", changes=[(main, Decimal("8"))], reason="Opening", idempotency_key=uuid.uuid4())
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=product.pk, kind="receive", changes=[(branch, Decimal("4"))], reason="Opening", idempotency_key=uuid.uuid4())
        product.is_archived = True
        product.save(update_fields=("is_archived",))
        exported = self.client.get(reverse("export_products"))
        csv_data = b"".join(exported.streaming_content)

        target_org = Organization.objects.create(name="Target")
        target_user = User.objects.create_user(username="target", password="test-pass-12345")
        Membership.objects.create(user=target_user, organization=target_org, role=Membership.Role.OWNER)
        Category.objects.create(organization=target_org, name="Filters", code_prefix="FIL")
        StockLocation.objects.create(organization=target_org, name="Main", code="MAIN")
        StockLocation.objects.create(organization=target_org, name="Branch", code="BRANCH")
        self.client.force_login(target_user)
        upload = SimpleUploadedFile("export.csv", csv_data, content_type="text/csv")
        preview = self.client.post(reverse("import_upload"), {"file": upload})
        self.assertEqual(preview.status_code, 302)
        batch = ImportBatch.objects.get(organization=target_org)
        self.assertEqual(batch.rows.count(), 2)
        self.assertEqual(list(batch.rows.values_list("errors", flat=True)), [[], []])
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        imported = Product.objects.get(organization=target_org)
        self.assertTrue(imported.is_archived)
        self.assertEqual(imported.codes.count(), 2)
        balances = {balance.location.code: balance.on_hand for balance in StockBalance.objects.filter(product=imported).select_related("location")}
        self.assertEqual(balances, {"MAIN": Decimal("8.000"), "BRANCH": Decimal("4.000")})

    def test_repeated_primary_code_with_conflicting_product_details_is_blocked(self):
        response = self.upload_csv("product_name,category,stock_code,location_code,quantity\nOil Filter,Filters,PART1,MAIN,1\nDifferent Part,Filters,PART1,MAIN,2\n")
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(organization=self.organization)
        self.assertTrue(batch.rows.get(row_number=3).errors)
        self.client.post(reverse("import_commit", args=(batch.pk,)))
        self.assertFalse(Product.objects.filter(organization=self.organization).exists())


class ExistingSupplierImportConcurrencyTests(TransactionTestCase):
    reset_sequences=True

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_batches_cannot_assign_one_supplier_code_to_two_products(self):
        from commerce.models import Party, SupplierProductCode
        user=User.objects.create_user(username="import-concurrent-owner",password="test-pass-12345")
        organization=Organization.objects.create(name="Import supplier concurrency")
        Membership.objects.create(user=user,organization=organization,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=organization,name="Parts",code_prefix="PAR")
        StockLocation.objects.create(organization=organization,name="Main",code="MAIN")
        supplier=Party.objects.create(organization=organization,kind=Party.Kind.SUPPLIER,name="Shared supplier")
        first=create_product(organization=organization,actor=user,category=category,name="First item",existing_code="IMPORT-RACE-1")
        second=create_product(organization=organization,actor=user,category=category,name="Second item",existing_code="IMPORT-RACE-2")
        batches=[]
        for product,name in ((first,"First item"),(second,"Second item")):
            content=(f'product_name,category,stock_code,supplier_codes,location_code,quantity\n{name},Parts,{product.primary_code},'
                f'"[{{""supplier"":""Shared supplier"",""code"":""SAME-IMPORT-CODE""}}]",MAIN,2\n').encode()
            batch=preview_import(organization=organization,actor=user,
                uploaded_file=SimpleUploadedFile(f"{name}.csv",content,content_type="text/csv"))
            row=batch.rows.get()
            self.assertTrue(row.errors)
            use_existing_import_product(organization=organization,actor=user,batch_id=batch.pk,row_id=row.pk,apply_supplier_codes=True)
            batches.append(batch.pk)

        start=Barrier(2)
        def run(batch_id):
            close_old_connections()
            try:
                start.wait(timeout=10)
                try:
                    commit_import(organization=organization,actor=user,batch_id=batch_id)
                    return "committed"
                except ImportValidationError:
                    return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(run,batches))
        self.assertEqual(sorted(results),["committed","conflict"])
        self.assertEqual(SupplierProductCode.objects.filter(organization=organization,supplier=supplier,code="SAME-IMPORT-CODE").count(),1)
        self.assertEqual(StockBalance.objects.filter(organization=organization).count(),1)

class DraftPurchaseOrderImportConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_commit_of_same_batch_creates_one_draft(self):
        user = User.objects.create_user(username="po-import-race", password="test-pass-12345")
        organization = Organization.objects.create(name="PO import race")
        Membership.objects.create(user=user, organization=organization, role=Membership.Role.OWNER)
        category = Category.objects.create(organization=organization, name="Parts", code_prefix="RAC")
        StockLocation.objects.create(organization=organization, name="Main", code="MAIN")
        Party.objects.create(organization=organization, kind=Party.Kind.SUPPLIER, name="Exact Supplier")
        create_product(organization=organization, actor=user, category=category, name="Oil filter", unit="each", existing_code="OIL-1")
        values = {"record_type":"purchase-orders", "record_id":"77", "line_id":"88", "status":"draft",
            "created_at":timezone.now().isoformat(), "party_name":"Exact Supplier", "location_name":"Main", "product_code":"OIL-1",
            "product_description":"Imported", "product_unit":"each", "product_unit_verified":"true", "quantity":"1", "quantity_received":"0"}
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader(); writer.writerow(values)
        batch = stage_purchase_order_import(organization=organization, actor=user,
            uploaded_file=SimpleUploadedFile("race.csv", stream.getvalue().encode()))
        start = Barrier(2)
        def run():
            close_old_connections()
            try:
                start.wait(timeout=10)
                _, created = commit_purchase_order_import(organization=organization, actor=user, batch_id=batch.pk)
                return created
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: run(), range(2)))
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertEqual(PurchaseOrder.objects.filter(organization=organization).count(), 1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_duplicate_batches_of_same_export_create_one_draft(self):
        user = User.objects.create_user(username="po-import-duplicate-race", password="test-pass-12345")
        organization = Organization.objects.create(name="PO duplicate import race")
        Membership.objects.create(user=user, organization=organization, role=Membership.Role.OWNER)
        category = Category.objects.create(organization=organization, name="Parts", code_prefix="DUP")
        StockLocation.objects.create(organization=organization, name="Main", code="MAIN")
        Party.objects.create(organization=organization, kind=Party.Kind.SUPPLIER, name="Exact Supplier")
        create_product(organization=organization, actor=user, category=category, name="Oil filter", unit="each", existing_code="OIL-1")
        values = {"record_type":"purchase-orders", "record_id":"77", "line_id":"88", "status":"draft",
            "created_at":"2026-01-01T00:00:00+00:00", "party_name":"Exact Supplier", "location_name":"Main", "product_code":"OIL-1",
            "product_description":"Imported", "product_unit":"each", "product_unit_verified":"true", "quantity":"1", "quantity_received":"0"}
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader(); writer.writerow(values)
        payload = stream.getvalue().encode()
        batches = [stage_purchase_order_import(organization=organization, actor=user,
            uploaded_file=SimpleUploadedFile(f"race-{index}.csv", payload)) for index in range(2)]
        start = Barrier(2)
        def run(batch_id):
            close_old_connections()
            try:
                start.wait(timeout=10)
                try:
                    _, created = commit_purchase_order_import(organization=organization, actor=user, batch_id=batch_id)
                    return "created" if created else "replayed"
                except PurchaseOrderImportError as error:
                    if "already imported" not in str(error):
                        raise
                    return "duplicate"
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run, [batch.pk for batch in batches]))
        self.assertEqual(sorted(outcomes), ["created", "duplicate"])
        self.assertEqual(PurchaseOrder.objects.filter(organization=organization).count(), 1)

class HistoricalQuoteImportTests(TestCase):
    def setUp(self):
        from commerce.models import Quote, SalesOrder
        self.Quote = Quote
        self.SalesOrder = SalesOrder
        self.user = User.objects.create_user(username="quote-import-owner", password="test-pass-12345")
        self.organization = Organization.objects.create(name="Quote migration workspace")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        self.category = Category.objects.create(organization=self.organization, name="Quote parts", code_prefix="QPT")
        self.product = create_product(organization=self.organization, actor=self.user, category=self.category,
            name="Current catalogue label", unit="each", existing_code="Q-100")
        self.customer = Party.objects.create(organization=self.organization, kind=Party.Kind.CUSTOMER, name="Apex Customer")
        self.created_at = timezone.now().replace(microsecond=0) - timedelta(days=90)

    def csv_upload(self, *, record_id="Q-42", status="accepted", unit="each", verified="true", customer="Apex Customer", created_at=None):
        values = {"record_type":"quotes", "record_id":record_id, "line_id":"QL-8", "status":status,
            "created_at":(created_at or self.created_at).isoformat(), "reviewed_at":"", "related_record_id":"ENQ-11",
            "party_name":customer, "location_name":"", "reason":"", "product_code":"Q-100",
            "product_description":"Saved quotation description", "product_unit":unit, "product_unit_verified":verified,
            "quantity":"4.250", "quantity_received":"", "restock_quantity":"",
            "unit_price_amount_no_currency_or_tax":"19.95",
            "price_note":"Saved amount only; currency and tax are not configured."}
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader(); writer.writerow(values)
        return SimpleUploadedFile("quotes.csv", stream.getvalue().encode(), content_type="text/csv")

    def stage(self, upload=None, source_key="legacy-main"):
        from .quote_history import stage_quote_history_import
        return stage_quote_history_import(organization=self.organization, actor=self.user,
            uploaded_file=upload or self.csv_upload(), source_workspace_key=source_key)

    def commit(self, batch, confirmed=True):
        from .quote_history import commit_quote_history_import
        return commit_quote_history_import(organization=self.organization, actor=self.user,
            batch_id=batch.pk, source_confirmed=confirmed)

    def test_preview_then_commit_preserves_source_history_without_operational_effects(self):
        from inventory.models import StockReservation
        from .quote_history import QuoteHistoryImportError
        batch = self.stage()
        self.assertEqual(batch.errors, [])
        self.assertEqual(self.Quote.objects.filter(organization=self.organization).count(), 0)
        with self.assertRaises(QuoteHistoryImportError):
            self.commit(batch, confirmed=False)
        batch, created = self.commit(batch)
        self.assertTrue(created)
        quote = self.Quote.objects.get(organization=self.organization)
        line = quote.lines.get()
        self.assertEqual(quote.status, self.Quote.Status.ACCEPTED)
        self.assertEqual(quote.created_at, self.created_at)
        self.assertEqual(quote.customer_name_snapshot, "Apex Customer")
        self.assertEqual(quote.contact_email_snapshot, "")
        self.assertEqual(line.description, "Saved quotation description")
        self.assertEqual(line.quantity, Decimal("4.250"))
        self.assertEqual(line.unit_price, Decimal("19.95"))
        source = quote.imported_source
        self.assertEqual(source.source_workspace_key, "legacy-main")
        self.assertEqual(source.source_record_id, "Q-42")
        self.assertEqual(source.source_enquiry_id_snapshot, "ENQ-11")
        self.assertEqual(self.SalesOrder.objects.filter(organization=self.organization).count(), 0)
        self.assertFalse(StockReservation.objects.filter(organization=self.organization).exists())
        self.assertFalse(StockTransaction.objects.filter(organization=self.organization).exists())
        _, created_again = self.commit(batch)
        self.assertFalse(created_again)
        self.assertEqual(self.Quote.objects.filter(organization=self.organization).count(), 1)

    def test_overlapping_source_id_from_same_workspace_is_rejected(self):
        from .quote_history import QuoteHistoryImportError
        first = self.stage()
        self.commit(first)
        second = self.stage(self.csv_upload(record_id="Q-42", status="declined", created_at=self.created_at + timedelta(days=1)))
        with self.assertRaisesRegex(QuoteHistoryImportError, "already imported"):
            self.commit(second)
        self.assertEqual(self.Quote.objects.filter(organization=self.organization).count(), 1)

    def test_same_source_id_in_different_source_workspaces_is_distinct(self):
        first = self.stage(source_key="legacy-a")
        second = self.stage(self.csv_upload(), source_key="legacy-b")
        self.commit(first); self.commit(second)
        self.assertEqual(self.Quote.objects.filter(organization=self.organization).count(), 2)

    def test_rejects_unknown_status_unverified_or_mismatched_unit_and_foreign_names(self):
        from .quote_history import QuoteHistoryImportError
        for upload in (self.csv_upload(status="mystery"), self.csv_upload(verified="false"),
                       self.csv_upload(unit="box"), self.csv_upload(customer="Unknown Customer")):
            batch = self.stage(upload)
            self.assertTrue(batch.errors)
            with self.assertRaises(QuoteHistoryImportError):
                self.commit(batch)
        self.assertEqual(self.Quote.objects.filter(organization=self.organization).count(), 0)

    def test_cleanup_deletes_only_expired_previews_and_retains_completed(self):
        from django.core.management import call_command
        preview = self.stage()
        completed = self.stage(self.csv_upload(record_id="Q-43"))
        self.commit(completed)
        old = timezone.now() - timedelta(days=31)
        type(preview).objects.filter(pk=preview.pk).update(created_at=old)
        type(completed).objects.filter(pk=completed.pk).update(created_at=old)
        call_command("expire_quote_history_previews", stdout=io.StringIO())
        self.assertFalse(type(preview).objects.filter(pk=preview.pk).exists())
        self.assertTrue(type(completed).objects.filter(pk=completed.pk).exists())

    def test_upload_route_is_reachable_and_preview_requires_workspace_key(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("quote_history_import_upload"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "stable source workspace key")


class HistoricalSalesOrderImportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="order-import-owner", password="test-pass-12345")
        self.organization = Organization.objects.create(name="Order migration workspace")
        Membership.objects.create(user=self.user, organization=self.organization, role=Membership.Role.OWNER)
        self.category = Category.objects.create(organization=self.organization, name="Order parts", code_prefix="OPT")
        self.location = StockLocation.objects.create(organization=self.organization, name="Main", code="MAIN")
        self.customer = Party.objects.create(organization=self.organization, kind=Party.Kind.CUSTOMER, name="Apex Customer")
        self.product = create_product(organization=self.organization, actor=self.user, category=self.category,
            name="Imported order product", unit="each", existing_code="ORD-100")
        self.source_created_at = timezone.now().replace(microsecond=0) - timedelta(days=90)
        Product.objects.filter(pk=self.product.pk).update(updated_at=self.source_created_at - timedelta(days=1))

    def upload(self, **changes):
        values = {
            "record_type":"orders", "record_id":"SO-42", "line_id":"SOL-7", "status":"open",
            "created_at":self.source_created_at.isoformat(), "reviewed_at":"", "related_record_id":"",
            "party_name":"Apex Customer", "location_name":"Main", "reason":"", "product_code":"ORD-100",
            "product_description":"Saved sales description", "product_unit":"each", "product_unit_verified":"true",
            "quantity":"4.250", "quantity_received":"", "restock_quantity":"",
            "unit_price_amount_no_currency_or_tax":"19.95",
            "price_note":"Saved amount only; currency and tax are not configured.",
            "quantity_dispatched":"0.000", "fulfillment_history_complete":"True",
        }
        values.update(changes)
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader(); writer.writerow(values)
        return SimpleUploadedFile("sales-orders.csv", stream.getvalue().encode(), content_type="text/csv")

    def stage(self, upload=None, source_key="legacy-orders"):
        from .sales_order_import import stage_sales_order_import
        return stage_sales_order_import(organization=self.organization, actor=self.user,
            uploaded_file=upload or self.upload(), source_workspace_key=source_key)

    def commit(self, batch, confirmed=True):
        from .sales_order_import import commit_sales_order_import
        return commit_sales_order_import(organization=self.organization, actor=self.user,
            batch_id=batch.pk, source_confirmed=confirmed)

    def test_commit_creates_nonreserving_draft_and_activation_is_a_separate_stock_checked_action(self):
        from commerce.services import activate_imported_sales_order
        from inventory.models import StockReservation
        from inventory.services import InsufficientStock
        from .sales_order_import import SalesOrderImportError
        batch = self.stage()
        self.assertEqual(batch.errors, [])
        with self.assertRaises(SalesOrderImportError):
            self.commit(batch, confirmed=False)
        batch, created = self.commit(batch)
        self.assertTrue(created)
        order = SalesOrder.objects.get(organization=self.organization)
        line = order.lines.get()
        self.assertEqual(order.status, SalesOrder.Status.DRAFT)
        self.assertEqual(order.created_at, self.source_created_at)
        self.assertEqual(line.description, "Saved sales description")
        self.assertEqual(line.quantity, Decimal("4.250"))
        self.assertEqual(line.unit_price, Decimal("19.95"))
        self.assertFalse(StockReservation.objects.filter(sales_order=order).exists())
        with self.assertRaises(InsufficientStock):
            activate_imported_sales_order(organization=self.organization, actor=self.user, order_id=order.pk)
        order.refresh_from_db()
        self.assertEqual(order.status, SalesOrder.Status.DRAFT)
        self.assertFalse(StockReservation.objects.filter(sales_order=order).exists())
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=self.product.pk,
            kind="receive", changes=[(self.location, Decimal("8"))], reason="Reviewed stock receipt", idempotency_key=uuid.uuid4())
        movements_before = StockTransaction.objects.filter(organization=self.organization).count()
        active = activate_imported_sales_order(organization=self.organization, actor=self.user, order_id=order.pk)
        self.assertEqual(active.status, SalesOrder.Status.OPEN)
        self.assertEqual(StockReservation.objects.get(sales_order=order).quantity_reserved, Decimal("4.250"))
        self.assertEqual(StockTransaction.objects.filter(organization=self.organization).count(), movements_before)

    def test_rejects_dispatched_or_ambiguous_history_and_nonopen_status(self):
        from .sales_order_import import SalesOrderImportError
        for changes in (
            {"quantity_dispatched":"0.001"},
            {"fulfillment_history_complete":"False"},
            {"quantity_dispatched":""},
            {"product_unit_verified":"false"},
        ):
            batch = self.stage(self.upload(**changes))
            if changes.get("product_unit_verified") == "false":
                self.assertTrue(batch.errors, changes)
            else:
                self.assertFalse(batch.errors, changes)
                self.assertEqual(batch.excluded_documents, 1)
            with self.assertRaises(SalesOrderImportError):
                self.commit(batch)
        self.assertFalse(SalesOrder.objects.filter(organization=self.organization).exists())

    def test_imported_draft_is_not_presented_as_confirmed_or_pickable(self):
        self.client.force_login(self.user)
        batch = self.stage()
        self.commit(batch)
        order = SalesOrder.objects.get(organization=self.organization)
        self.assertEqual(self.client.get(reverse("order_confirmation", args=(order.pk,))).status_code, 404)
        self.assertEqual(self.client.get(reverse("order_picking_list", args=(order.pk,))).status_code, 404)

    def test_mixed_export_imports_only_eligible_orders_and_reports_exclusions(self):
        base_upload = self.upload()
        base = next(csv.DictReader(io.StringIO(base_upload.read().decode("utf-8"))))
        rows = [
            dict(base, record_id="SO-42"),
            dict(base, record_id="SO-43", status="complete"),
            dict(base, record_id="SO-44", status="cancelled"),
            dict(base, record_id="SO-45", quantity_dispatched="0.500"),
            dict(base, record_id="SO-46", fulfillment_history_complete="false"),
        ]
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader(); writer.writerows(rows)
        upload = SimpleUploadedFile("mixed-orders.csv", stream.getvalue().encode(), content_type="text/csv")
        batch = self.stage(upload)
        self.assertEqual(batch.errors, [])
        self.assertEqual(len(batch.documents), 1)
        self.assertEqual(batch.documents[0]["source_record_id"], "SO-42")
        self.assertEqual(batch.excluded_documents, 4)
        self.assertEqual(len(batch.excluded_reasons), 4)
        self.assertTrue(any("complete" in entry["reason"] for entry in batch.excluded_reasons))
        self.assertTrue(any("cancelled" in entry["reason"] for entry in batch.excluded_reasons))
        self.commit(batch)
        self.assertEqual(SalesOrder.objects.filter(organization=self.organization).count(), 1)
        self.assertEqual(SalesOrder.objects.get(organization=self.organization).status, SalesOrder.Status.DRAFT)

    def test_unknown_source_status_and_malformed_eligible_order_still_block_commit(self):
        from .sales_order_import import SalesOrderImportError
        for changes in ({"status":"shipped"}, {"quantity":"not-a-number"}):
            batch = self.stage(self.upload(**changes))
            self.assertTrue(batch.errors, changes)
            self.assertEqual(batch.excluded_documents, 0)
            with self.assertRaises(SalesOrderImportError):
                self.commit(batch)

    def test_source_identity_blocks_overlap_and_same_file_replay(self):
        from .sales_order_import import SalesOrderImportError
        first = self.stage()
        self.commit(first)
        self.assertFalse(self.commit(first)[1])
        second = self.stage(self.upload(), source_key="legacy-orders")
        with self.assertRaisesRegex(SalesOrderImportError, "already imported"):
            self.commit(second)
        self.assertEqual(SalesOrder.objects.filter(organization=self.organization).count(), 1)

    def test_preview_route_is_tenant_scoped_and_uses_explicit_authority(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("sales_order_import_upload")).status_code, 200)
        response = self.client.post(reverse("sales_order_import_upload"), {
            "file":self.upload(), "source_workspace_key":"legacy-orders",
        })
        self.assertEqual(response.status_code, 302)
        batch = SalesOrderImportBatch.objects.get(organization=self.organization)
        self.assertEqual(batch.errors, [])
        self.assertEqual(self.client.get(reverse("sales_order_import_detail", args=(batch.pk,))).status_code, 200)

    def test_cleanup_expires_only_previews_and_retains_completed_source_identity(self):
        from django.core.management import call_command
        preview = self.stage()
        completed = self.stage(self.upload(record_id="SO-43"))
        self.commit(completed)
        old = timezone.now() - timedelta(days=31)
        SalesOrderImportBatch.objects.filter(pk__in=(preview.pk, completed.pk)).update(created_at=old)
        call_command("expire_sales_order_previews", stdout=io.StringIO())
        self.assertFalse(SalesOrderImportBatch.objects.filter(pk=preview.pk).exists())
        self.assertTrue(SalesOrderImportBatch.objects.filter(pk=completed.pk).exists())
        self.assertTrue(completed.source_documents.exists())

    def test_export_proves_zero_dispatch_and_flags_incomplete_legacy_history(self):
        from commerce.models import DispatchRequest
        from commerce.services import create_order, dispatch_order
        self.client.force_login(self.user)
        apply_stock_transaction(organization=self.organization, actor=self.user, product_id=self.product.pk,
            kind="receive", changes=[(self.location, Decimal("10"))], reason="Opening stock", idempotency_key=uuid.uuid4())
        order = create_order(organization=self.organization, actor=self.user, customer=self.customer,
            location=self.location, lines=[(self.product.pk, "4", "19.95")])
        line = order.lines.get()
        dispatch_order(organization=self.organization, actor=self.user, order=order,
            idempotency_key=uuid.uuid4(), quantities={line.pk:"1.250"})

        def export_row():
            response = self.client.get(reverse("order_export"))
            return next(csv.DictReader(io.StringIO(b"".join(response.streaming_content).decode("utf-8"))))

        row = export_row()
        self.assertEqual(Decimal(row["quantity_dispatched"]), Decimal("1.250"))
        self.assertEqual(row["fulfillment_history_complete"].casefold(), "true")
        legacy = DispatchRequest.objects.create(organization=self.organization, idempotency_key=uuid.uuid4(),
            fingerprint="0" * 64, sales_order=order, created_by=self.user)
        row = export_row()
        self.assertEqual(Decimal(row["quantity_dispatched"]), Decimal("1.250"))
        self.assertEqual(row["fulfillment_history_complete"].casefold(), "false")
        legacy.delete()
        DispatchRequest.objects.create(organization=self.organization, idempotency_key=uuid.uuid4(),
            fingerprint="1" * 64, sales_order=None, created_by=self.user)
        row = export_row()
        self.assertEqual(row["fulfillment_history_complete"].casefold(), "false")


class ImportedOrderActivationConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    @skipUnlessDBFeature("has_select_for_update")
    def test_competing_draft_activations_cannot_overreserve_stock(self):
        from .sales_order_import import stage_sales_order_import, commit_sales_order_import
        from inventory.models import StockReservation
        user = User.objects.create_user(username="order-activation-race", password="test-pass-12345")
        organization = Organization.objects.create(name="Imported activation race")
        Membership.objects.create(user=user, organization=organization, role=Membership.Role.OWNER)
        category = Category.objects.create(organization=organization, name="Race parts", code_prefix="RAC")
        location = StockLocation.objects.create(organization=organization, name="Main", code="MAIN")
        customer = Party.objects.create(organization=organization, kind=Party.Kind.CUSTOMER, name="Race customer")
        product = create_product(organization=organization, actor=user, category=category,
            name="Race product", unit="each", existing_code="RACE-1")
        apply_stock_transaction(organization=organization, actor=user, product_id=product.pk,
            kind="receive", changes=[(location, Decimal("5"))], reason="Opening stock",
            idempotency_key=uuid.uuid4())
        created = timezone.now() - timedelta(days=30)
        rows = []
        for source_id in ("SO-101", "SO-102"):
            rows.append({
                "record_type":"orders", "record_id":source_id, "line_id":f"{source_id}-1", "status":"open",
                "created_at":created.isoformat(), "reviewed_at":"", "related_record_id":"",
                "party_name":customer.name, "location_name":location.name, "reason":"",
                "product_code":"RACE-1", "product_description":"Race item", "product_unit":"each",
                "product_unit_verified":"true", "quantity":"4.000", "quantity_received":"",
                "restock_quantity":"", "unit_price_amount_no_currency_or_tax":"1.00",
                "price_note":"Saved amount only; currency and tax are not configured.",
                "quantity_dispatched":"0.000", "fulfillment_history_complete":"true",
            })
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=COMMERCIAL_EXPORT_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
        batch = stage_sales_order_import(
            organization=organization, actor=user,
            uploaded_file=SimpleUploadedFile("activation-race.csv", stream.getvalue().encode()),
            source_workspace_key="activation-race",
        )
        batch, created_batch = commit_sales_order_import(
            organization=organization, actor=user, batch_id=batch.pk, source_confirmed=True,
        )
        self.assertTrue(created_batch)
        order_ids = list(SalesOrder.objects.filter(organization=organization, status=SalesOrder.Status.DRAFT)
            .order_by("pk").values_list("pk", flat=True))
        self.assertEqual(len(order_ids), 2)
        start = Barrier(2)

        def activate(order_id):
            close_old_connections()
            try:
                start.wait(timeout=10)
                from commerce.services import CommerceError, activate_imported_sales_order
                from inventory.services import StockError
                try:
                    activate_imported_sales_order(organization=organization, actor=user, order_id=order_id)
                    return "activated"
                except (CommerceError, StockError):
                    return "insufficient"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(activate, order_ids))
        self.assertEqual(sorted(outcomes), ["activated", "insufficient"])
        self.assertEqual(SalesOrder.objects.filter(organization=organization, status=SalesOrder.Status.OPEN).count(), 1)
        self.assertEqual(SalesOrder.objects.filter(organization=organization, status=SalesOrder.Status.DRAFT).count(), 1)
        reservations = StockReservation.objects.filter(organization=organization, product=product)
        self.assertEqual(reservations.count(), 1)
        self.assertEqual(reservations.get().quantity_reserved, Decimal("4.000"))
