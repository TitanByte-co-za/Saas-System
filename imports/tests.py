import io
import json
import csv
import uuid
from decimal import Decimal
from openpyxl import Workbook
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.db import close_old_connections
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from accounts.models import Membership, Organization
from catalog.models import Category, Product, ProductCode, StockLocation
from catalog.services import create_product
from inventory.models import StockBalance, StockTransaction
from inventory.services import apply_stock_transaction
from .models import ImportBatch
from .services import ImportValidationError, csv_safe, correct_import_row, use_existing_import_product, preview_import, commit_import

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
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(run,batches))
        self.assertEqual(sorted(results),["committed","conflict"])
        self.assertEqual(SupplierProductCode.objects.filter(organization=organization,supplier=supplier,code="SAME-IMPORT-CODE").count(),1)
        self.assertEqual(StockBalance.objects.filter(organization=organization).count(),1)
