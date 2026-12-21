import uuid
from decimal import Decimal
import csv
import io
from urllib.parse import parse_qs, urlsplit
from django.contrib.auth.models import User
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.db import connections, IntegrityError, transaction, close_old_connections
from django.db.models import Sum
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import monotonic, sleep
from accounts.models import Membership, Organization
from catalog.models import Category, Product, ProductCode, StockLocation
from catalog.services import create_product
from inventory.models import StockBalance, StockMovement, StockReservation
from inventory.services import InsufficientStock, apply_stock_transaction
from .models import Party, PartyImportBatch, ProductSupplierPreference, SupplierProductCode, PurchaseOrder, PurchaseOrderLine, Quote, SalesOrder, SalesOrderLine, SalesReturn, SupplierReturn, SalesEnquiry, SalesInvoice, SalesInvoiceSettings, SalesInvoiceLine, InvoicePaymentRecord
from .services import (CommerceError, approve_purchase_order, cancel_order, create_order,
                       dispatch_order, receive_purchase_order, create_quote, accept_quote, convert_quote_to_order,
                       create_sales_return, approve_sales_return, reject_sales_return, create_purchase_order,
                       create_supplier_return, dispatch_supplier_return)
from .services import create_invoice_draft, issue_sales_invoice, cancel_sales_invoice_draft, record_invoice_payment
from .reporting import operational_report, party_directory_csv
from .party_imports import commit_party_import, create_party_import_preview

class CommerceWorkflowTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="seller",password="test-pass-12345")
        self.org=Organization.objects.create(name="Tenant")
        Membership.objects.create(user=self.user,organization=self.org,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=self.org,name="Parts",code_prefix="PAR")
        self.product=create_product(organization=self.org,actor=self.user,category=category,name="Filter")
        self.location=StockLocation.objects.create(organization=self.org,name="Main",code="MAIN")
        self.customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Customer")
        self.supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Supplier")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("10"))],reason="Opening",idempotency_key=uuid.uuid4())

    def order(self,q=5):
        return create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,str(q),"2.50")])

    def test_manual_commercial_services_reject_stale_unit_snapshots(self):
        Product.objects.filter(pk=self.product.pk).update(unit="case")
        with self.assertRaisesMessage(CommerceError,"product's unit changed"):
            create_quote(organization=self.org,actor=self.user,customer=self.customer,lines=[(self.product.pk,"1","2.50")],expected_units={self.product.pk:"each"})
        with self.assertRaisesMessage(CommerceError,"product's unit changed"):
            create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"1","2.50")],expected_units={self.product.pk:"each"})
        with self.assertRaisesMessage(CommerceError,"product's unit changed"):
            create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"1")],expected_units={self.product.pk:"each"})
        self.assertFalse(Quote.objects.exists())
        self.assertFalse(SalesOrder.objects.exists())
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_commercial_csv_exports_are_streamed_safe_tenant_scoped_and_keep_empty_documents(self):
        from .models import Quote, QuoteLine, SalesOrderLine, PurchaseOrderLine, SalesReturnLine, SupplierReturn, SupplierReturnLine
        self.customer.name=" =2+2"; self.customer.save(update_fields=("name",))
        self.supplier.name="@Supplier"; self.supplier.save(update_fields=("name",))
        quote=create_quote(organization=self.org,actor=self.user,customer=self.customer,lines=[(self.product.pk,"2","12.50")])
        quote_line=quote.lines.get(); quote_line.description=" =HYPERLINK(\"x\")"; quote_line.save(update_fields=("description",))
        empty_quote=Quote.objects.create(organization=self.org,customer=self.customer,created_by=self.user)
        order=self.order(2); order_line=order.lines.get(); order_line.description="+Order detail"; order_line.save(update_fields=("description",))
        empty_order=SalesOrder.objects.create(organization=self.org,customer=self.customer,location=self.location,created_by=self.user)
        purchase=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"4")])
        purchase_line=purchase.lines.get(); purchase_line.description="-Purchase description"; purchase_line.save(update_fields=("description",))
        empty_purchase=PurchaseOrder.objects.create(organization=self.org,supplier=self.supplier,location=self.location,created_by=self.user)
        supplier_return=SupplierReturn.objects.create(organization=self.org,purchase_order=purchase,idempotency_key=uuid.uuid4(),
            request_fingerprint="c"*64,reason="Damaged delivery",created_by=self.user)
        SupplierReturnLine.objects.create(supplier_return=supplier_return,purchase_order_line=purchase_line,quantity=Decimal("1"))
        empty_supplier_return=SupplierReturn.objects.create(organization=self.org,purchase_order=purchase,idempotency_key=uuid.uuid4(),
            request_fingerprint="d"*64,reason="Empty supplier return",created_by=self.user)
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={order_line.pk:"1"})
        returned,_=create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=order_line.pk,
            quantity="1",reason="@Return reason",idempotency_key=uuid.uuid4())
        empty_return=SalesReturn.objects.create(organization=self.org,order=order,idempotency_key=uuid.uuid4(),
            request_fingerprint="a"*64,reason="Empty return",created_by=self.user)

        foreign=Organization.objects.create(name="Foreign workspace")
        foreign_user=User.objects.create_user(username="commercial-export-foreign",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Other parts",code_prefix="OTH")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Foreign part")
        foreign_location=StockLocation.objects.create(organization=foreign,name="Foreign warehouse",code="FOREIGN")
        foreign_customer=Party.objects.create(organization=foreign,kind=Party.Kind.CUSTOMER,name="FOREIGN_CUSTOMER")
        foreign_supplier=Party.objects.create(organization=foreign,kind=Party.Kind.SUPPLIER,name="FOREIGN_SUPPLIER")
        secret=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Secret foreign item",existing_code="SECRET999")
        QuoteLine.objects.create(quote=empty_quote,product=secret,description="Foreign tenant line",quantity=Decimal("1"),unit_price=Decimal("9.99"))
        Quote.objects.create(organization=self.org,customer=foreign_customer,created_by=self.user)
        foreign_quote=Quote.objects.create(organization=foreign,customer=foreign_customer,created_by=foreign_user)
        foreign_order=SalesOrder.objects.create(organization=foreign,customer=foreign_customer,location=foreign_location,created_by=foreign_user)
        foreign_purchase=PurchaseOrder.objects.create(organization=foreign,supplier=foreign_supplier,location=foreign_location,created_by=foreign_user)
        foreign_return=SalesReturn.objects.create(organization=foreign,order=foreign_order,idempotency_key=uuid.uuid4(),
            request_fingerprint="b"*64,reason="Foreign return",created_by=foreign_user)
        foreign_supplier_return=SupplierReturn.objects.create(organization=foreign,purchase_order=foreign_purchase,idempotency_key=uuid.uuid4(),
            request_fingerprint="e"*64,reason="Foreign supplier return",created_by=foreign_user)
        SupplierReturnLine.objects.create(supplier_return=foreign_supplier_return,purchase_order_line=PurchaseOrderLine.objects.create(
            order=foreign_purchase,product=secret,quantity=Decimal("1")),quantity=Decimal("1"))
        self.client.force_login(self.user)
        cases=(
            ("quote_export",quote.pk,empty_quote.pk,"FOREIGN_CUSTOMER"),
            ("order_export",order.pk,empty_order.pk,"FOREIGN_CUSTOMER"),
            ("purchase_order_export",purchase.pk,empty_purchase.pk,"FOREIGN_SUPPLIER"),
            ("sales_return_export",returned.pk,empty_return.pk,"FOREIGN_CUSTOMER"),
            ("supplier_return_export",supplier_return.pk,empty_supplier_return.pk,"FOREIGN_SUPPLIER"),
        )
        for list_route,export_route in (("quote_list","quote_export"),("order_list","order_export"),
                ("purchase_order_list","purchase_order_export"),("sales_return_list","sales_return_export"),
                ("supplier_return_list","supplier_return_export")):
            self.assertContains(self.client.get(reverse(list_route)),reverse(export_route))
        for route,expected_id,empty_id,foreign_name in cases:
            with self.subTest(route=route):
                response=self.client.get(reverse(route))
                self.assertTrue(response.streaming)
                self.assertEqual(response["Cache-Control"],"private, no-store")
                raw=b"".join(response.streaming_content).decode("utf-8")
                rows=list(csv.DictReader(io.StringIO(raw)))
                self.assertEqual(len(rows),2)
                self.assertEqual({row["record_id"] for row in rows},{str(expected_id),str(empty_id)})
                self.assertTrue(all(row["product_code"]=="" for row in rows if row["record_id"]==str(empty_id)))
                self.assertNotIn(foreign_name,raw)
                self.assertIn("unit_price_amount_no_currency_or_tax",raw.splitlines()[0])
                self.assertNotIn("FOREIGN",raw)
                self.assertNotIn("SECRET999",raw)
                self.assertNotIn("Secret foreign item",raw)
        quote_csv=b"".join(self.client.get(reverse("quote_export")).streaming_content).decode("utf-8")
        self.assertIn("' =HYPERLINK",quote_csv)
        self.assertIn("' =2+2",quote_csv)
        order_csv=b"".join(self.client.get(reverse("order_export")).streaming_content).decode("utf-8")
        self.assertIn("'+Order detail",order_csv)
        po_csv=b"".join(self.client.get(reverse("purchase_order_export")).streaming_content).decode("utf-8")
        self.assertIn("'-Purchase description",po_csv)
        self.assertIn("No purchase order unit price is stored.",po_csv)
        return_csv=b"".join(self.client.get(reverse("sales_return_export")).streaming_content).decode("utf-8")
        self.assertIn("'@Return reason",return_csv)
        supplier_return_csv=b"".join(self.client.get(reverse("supplier_return_export")).streaming_content).decode("utf-8")
        self.assertIn("Damaged delivery",supplier_return_csv)
        self.assertIn("No supplier credit, refund, currency, or tax amount is stored.",supplier_return_csv)
        self.assertNotIn("FOREIGN",supplier_return_csv)

    def test_supplier_product_code_management_is_tenant_role_and_supplier_scoped(self):
        from django.core.exceptions import ValidationError
        from django.urls import reverse
        from .sourcing import add_supplier_product_code
        second_product=create_product(organization=self.org,actor=self.user,category=self.product.category,
            name="Air filter",existing_code="AIR-F1")
        self.client.force_login(self.user)
        add_url=reverse("product_supplier_code_add",args=(self.product.pk,))
        response=self.client.post(add_url,{"supplier":self.supplier.pk,"code":" vendor-007 "})
        self.assertRedirects(response,reverse("product_detail",args=(self.product.pk,)))
        first=SupplierProductCode.objects.get(organization=self.org,supplier=self.supplier,product=self.product)
        self.assertEqual(first.code,"VENDOR-007")
        self.assertContains(self.client.get(reverse("product_detail",args=(self.product.pk,))),"VENDOR-007")

        duplicate=self.client.post(add_url,{"supplier":self.supplier.pk,"code":"VENDOR-007"})
        self.assertEqual(duplicate.status_code,200)
        self.assertEqual(SupplierProductCode.objects.filter(organization=self.org,supplier=self.supplier,code="VENDOR-007").count(),1)
        other_supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Second supplier")
        allowed=self.client.post(add_url,{"supplier":other_supplier.pk,"code":"VENDOR-007"})
        self.assertRedirects(allowed,reverse("product_detail",args=(self.product.pk,)))
        self.assertEqual(SupplierProductCode.objects.filter(organization=self.org,code="VENDOR-007").count(),2)

        same_supplier_other_product=self.client.post(reverse("product_supplier_code_add",args=(second_product.pk,)),
            {"supplier":self.supplier.pk,"code":"VENDOR-007"})
        self.assertEqual(same_supplier_other_product.status_code,200)
        self.assertFalse(SupplierProductCode.objects.filter(organization=self.org,supplier=self.supplier,product=second_product).exists())

        archived_supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Archived supplier",is_archived=True)
        invalid=self.client.post(add_url,{"supplier":archived_supplier.pk,"code":"ARCHIVE-1"})
        self.assertEqual(invalid.status_code,200)
        self.assertFalse(SupplierProductCode.objects.filter(code="ARCHIVE-1").exists())

        foreign=Organization.objects.create(name="Supplier code other tenant")
        foreign_user=User.objects.create_user(username="supplier-code-foreign",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Parts",code_prefix="FPA")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Foreign")
        foreign_supplier=Party.objects.create(organization=foreign,kind=Party.Kind.SUPPLIER,name="Foreign supplier")
        foreign_code=add_supplier_product_code(organization=foreign,actor=foreign_user,product_id=foreign_product.pk,
            supplier_id=foreign_supplier.pk,code="REMOTE-1")
        with self.assertRaises(ValidationError):
            SupplierProductCode.objects.create(organization=self.org,supplier=self.supplier,product=foreign_product,code="BAD-PRODUCT-TENANT")
        with self.assertRaises(ValidationError):
            SupplierProductCode.objects.create(organization=self.org,supplier=foreign_supplier,product=self.product,code="BAD-SUPPLIER-TENANT")
        # Defend reads/exports even if a bulk write or database repair bypasses model.save().
        malformed=SupplierProductCode(organization=self.org,supplier=foreign_supplier,product=self.product,code="HIDDEN-FOREIGN")
        SupplierProductCode.objects.bulk_create([malformed])
        product_page=self.client.get(reverse("product_detail",args=(self.product.pk,)))
        self.assertNotContains(product_page,"HIDDEN-FOREIGN")
        self.assertNotContains(product_page,"Foreign supplier")
        exported=self.client.get(reverse("export_products"))
        self.assertNotIn("HIDDEN-FOREIGN",b"".join(exported.streaming_content).decode())
        self.assertEqual(self.client.post(reverse("product_supplier_code_delete",args=(self.product.pk,malformed.pk))).status_code,404)
        self.assertTrue(SupplierProductCode.objects.filter(pk=malformed.pk).exists())
        invalid_supplier=self.client.post(add_url,{"supplier":foreign_supplier.pk,"code":"REMOTE-2"})
        self.assertEqual(invalid_supplier.status_code,200)
        self.assertFalse(SupplierProductCode.objects.filter(code="REMOTE-2").exists())
        self.assertEqual(self.client.post(reverse("product_supplier_code_add",args=(foreign_product.pk,)),
            {"supplier":self.supplier.pk,"code":"REMOTE-3"}).status_code,404)
        self.assertEqual(self.client.post(reverse("product_supplier_code_delete",args=(self.product.pk,foreign_code.pk))).status_code,404)
        self.assertTrue(SupplierProductCode.objects.filter(pk=foreign_code.pk).exists())
        self.assertRedirects(self.client.post(reverse("product_supplier_code_delete",args=(self.product.pk,first.pk))),
            reverse("product_detail",args=(self.product.pk,)))
        self.assertFalse(SupplierProductCode.objects.filter(pk=first.pk).exists())
        second_product.is_archived=True
        second_product.save(update_fields=("is_archived","updated_at"))
        self.assertEqual(self.client.post(reverse("product_supplier_code_add",args=(second_product.pk,)),
            {"supplier":other_supplier.pk,"code":"ARCHIVED-P"}).status_code,404)

        readonly=User.objects.create_user(username="supplier-code-readonly",password="test-pass-12345")
        Membership.objects.create(user=readonly,organization=self.org,role=Membership.Role.READ_ONLY)
        self.client.force_login(readonly)
        denied=self.client.post(add_url,{"supplier":other_supplier.pk,"code":"READONLY-1"})
        self.assertRedirects(denied,reverse("dashboard"))
        self.assertFalse(SupplierProductCode.objects.filter(code="READONLY-1").exists())

    def test_purchase_receipt_scan_prefers_supplier_code_falls_back_and_other_scans_stay_global(self):
        from django.urls import reverse
        from catalog.models import ProductCode
        from .sourcing import add_supplier_product_code
        target=create_product(organization=self.org,actor=self.user,category=self.product.category,
            name="Target supplier part",existing_code="TARGET-01")
        # A global code can be the same string as another supplier's item number.
        ProductCode.objects.create(organization=self.org,product=self.product,code="VENDOR-001",source="alternate")
        supplier_code=add_supplier_product_code(organization=self.org,actor=self.user,product_id=target.pk,
            supplier_id=self.supplier.pk,code=" vendor-001 ")
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(target.pk,"4"),(self.product.pk,"2")])
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        target_line=po.lines.get(product=target)
        self.client.force_login(self.user)
        scan_url=reverse("purchase_order_receive_bulk",args=(po.pk,))
        transactions_before=StockMovement.objects.count()
        supplier_match=self.client.post(scan_url,{"action":"scan_lookup","scan_code":supplier_code.code.lower()})
        self.assertEqual(supplier_match.status_code,200)
        self.assertEqual(supplier_match.context["focus_field_name"],f"quantity_{target_line.pk}")
        self.assertContains(supplier_match,f"{target.name} found")
        global_match=self.client.post(scan_url,{"action":"scan_lookup","scan_code":self.product.primary_code})
        self.assertEqual(global_match.status_code,200)
        self.assertEqual(global_match.context["focus_field_name"],f"quantity_{po.lines.get(product=self.product).pk}")
        Party.objects.filter(pk=self.supplier.pk).update(is_archived=True)
        archived_supplier_match=self.client.post(scan_url,{"action":"scan_lookup","scan_code":supplier_code.code})
        self.assertEqual(archived_supplier_match.status_code,200)
        self.assertEqual(archived_supplier_match.context["focus_field_name"],f"quantity_{target_line.pk}")
        self.assertEqual(StockMovement.objects.count(),transactions_before)
        self.assertEqual(po.lines.get(product=target).quantity_received,Decimal("0.000"))

        apply_stock_transaction(organization=self.org,actor=self.user,product_id=target.pk,kind="receive",
            changes=[(self.location,Decimal("3"))],reason="Test stock",idempotency_key=uuid.uuid4())
        sales_order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(target.pk,"1","1.00")])
        dispatch_url=reverse("order_dispatch_bulk",args=(sales_order.pk,))
        movement_count=StockMovement.objects.count()
        dispatch_scan=self.client.post(dispatch_url,{"action":"scan_lookup","scan_code":supplier_code.code})
        self.assertEqual(dispatch_scan.status_code,200)
        self.assertContains(dispatch_scan,"This product is not listed on this sales order.")
        self.assertEqual(StockMovement.objects.count(),movement_count)

    def test_order_reserves_without_changing_physical_balance(self):
        order=self.order()
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))
        self.assertEqual(order.stock_reservations.get().open_quantity,Decimal("5"))
        self.client.force_login(self.user)
        response=self.client.get("/inventory/")
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["balances"][0].available,Decimal("5.000"))
        with self.assertRaises(InsufficientStock): self.order(6)

    def test_partial_dispatch_consumes_reserved_and_physical_once(self):
        order=self.order(); line=order.lines.get(); key=uuid.uuid4()
        txs=dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,quantities={line.pk:"2"})
        self.assertEqual(len(txs),1)
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,quantities={line.pk:"2"})
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("8.000"))
        self.assertEqual(order.stock_reservations.get().open_quantity,Decimal("3"))

    def test_order_picking_list_is_tenant_scoped_live_and_read_only(self):
        order=self.order(5)
        line=order.lines.get()
        line.description="Captured Filter Description"
        line.save(update_fields=("description",))
        self.product.name="Renamed catalogue item"
        self.product.save(update_fields=("name","updated_at"))
        self.client.force_login(self.user)
        url=reverse("order_picking_list",args=(order.pk,))
        movements_before=StockMovement.objects.count()
        balances_before=StockBalance.objects.get(product=self.product,location=self.location).on_hand
        initial=self.client.get(url)
        self.assertEqual(initial.status_code,200)
        self.assertIn("private",initial["Cache-Control"])
        self.assertIn("no-store",initial["Cache-Control"])
        self.assertContains(initial,"Captured Filter Description")
        self.assertContains(initial,"Renamed catalogue item")
        self.assertContains(initial,self.product.primary_code)
        self.assertContains(initial,"5.000")
        self.assertEqual(StockMovement.objects.count(),movements_before)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,balances_before)
        self.assertEqual(order.stock_reservations.get().open_quantity,Decimal("5"))

        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"2"})
        partial=self.client.get(url)
        self.assertEqual(partial.status_code,200)
        self.assertContains(partial,"2.000")
        self.assertContains(partial,"3.000")
        movement_count=StockMovement.objects.count()
        self.assertEqual(self.client.get(url).status_code,200)
        self.assertEqual(StockMovement.objects.count(),movement_count)

        cancel_order(organization=self.org,actor=self.user,order=order)
        cancelled=self.client.get(url)
        self.assertEqual(cancelled.status_code,200)
        self.assertContains(cancelled,"Cancelled")
        self.assertContains(cancelled,"0.000")

        foreign=Organization.objects.create(name="Picking list other tenant")
        foreign_user=User.objects.create_user(username="picking-list-foreign",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        self.client.force_login(foreign_user)
        self.assertEqual(self.client.get(url).status_code,404)

    def test_delivery_notes_capture_exact_dispatch_lines_are_idempotent_and_tenant_scoped(self):
        from .models import DispatchLine, DispatchRequest
        from django.urls import reverse
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,
            name="Second dispatched product",existing_code="DISPATCH-2")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",
            changes=[(self.location,Decimal("6"))],reason="Opening",idempotency_key=uuid.uuid4())
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(self.product.pk,"5","2.50"),(second.pk,"4","3.00")])
        first_line=order.lines.get(product=self.product)
        second_line=order.lines.get(product=second)
        self.product.name="Renamed after order"
        self.product.save(update_fields=("name","updated_at"))
        before_empty=(StockMovement.objects.count(),StockBalance.objects.get(product=self.product,location=self.location).on_hand)
        with self.assertRaises(CommerceError):
            dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={})
        self.assertFalse(DispatchRequest.objects.filter(organization=self.org,sales_order=order).exists())
        self.assertEqual(order.stock_reservations.get(product=self.product).quantity_fulfilled,Decimal("0.000"))
        self.assertEqual((StockMovement.objects.count(),StockBalance.objects.get(product=self.product,location=self.location).on_hand),before_empty)
        key=uuid.uuid4()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,
            quantities={first_line.pk:"2",second_line.pk:"3"})
        dispatch=DispatchRequest.objects.get(organization=self.org,idempotency_key=key)
        self.assertEqual(dispatch.sales_order_id,order.pk)
        self.assertEqual(dispatch.customer_name_snapshot,self.customer.name)
        self.assertEqual(list(dispatch.lines.order_by("pk").values_list("sales_order_line_id","quantity")),
            [(first_line.pk,Decimal("2.000")),(second_line.pk,Decimal("3.000"))])
        self.assertEqual(dispatch.lines.get(sales_order_line=first_line).description_snapshot,"Filter")
        self.assertEqual(dispatch.lines.get(sales_order_line=first_line).product_code_snapshot,self.product.primary_code)

        # A retry of the identical dispatch key returns its existing durable document.
        self.assertEqual(dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,
            quantities={first_line.pk:"2",second_line.pk:"3"}),[])
        self.assertEqual(DispatchRequest.objects.filter(organization=self.org,sales_order=order).count(),1)
        self.assertEqual(dispatch.lines.count(),2)

        self.client.force_login(self.user)
        url=reverse("order_delivery_note",args=(order.pk,dispatch.pk))
        before=(StockMovement.objects.count(),list(StockBalance.objects.filter(organization=self.org).order_by("pk").values_list("pk","on_hand")),
            list(order.stock_reservations.order_by("pk").values_list("pk","quantity_fulfilled","quantity_released")))
        note=self.client.get(url)
        self.assertEqual(note.status_code,200)
        self.assertIn("no-store",note["Cache-Control"])
        self.assertContains(note,"DELIVERY NOTE")
        self.assertContains(note,"Filter")
        self.assertContains(note,"DISPATCH-2")
        self.assertContains(note,"2.000")
        self.assertContains(note,"3.000")
        self.assertNotContains(note,"Renamed after order")
        self.assertNotContains(note,"2.50")
        after=(StockMovement.objects.count(),list(StockBalance.objects.filter(organization=self.org).order_by("pk").values_list("pk","on_hand")),
            list(order.stock_reservations.order_by("pk").values_list("pk","quantity_fulfilled","quantity_released")))
        self.assertEqual(after,before)
        self.assertContains(self.client.get(reverse("order_detail",args=(order.pk,))),f"Dispatch #{dispatch.pk}")

        second_key=uuid.uuid4()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=second_key,quantities={first_line.pk:"1"})
        second_dispatch=DispatchRequest.objects.get(organization=self.org,idempotency_key=second_key)
        self.assertNotEqual(second_dispatch.pk,dispatch.pk)
        self.assertEqual(second_dispatch.lines.get().quantity,Decimal("1.000"))

        foreign=Organization.objects.create(name="Foreign delivery-note workspace")
        foreign_user=User.objects.create_user(username="foreign-delivery-note",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        self.client.force_login(foreign_user)
        self.assertEqual(self.client.get(url).status_code,404)

    def test_delivery_note_csv_is_streamed_formula_safe_and_tenant_scoped(self):
        from .models import DispatchLine, DispatchRequest
        self.customer.name="@Customer"
        self.customer.save(update_fields=("name",))
        order=self.order(2)
        line=order.lines.get()
        line.description="=Packed description"
        line.save(update_fields=("description",))
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"1.250"})
        dispatch=DispatchRequest.objects.get(organization=self.org,sales_order=order)
        dispatch_line=DispatchLine.objects.get(dispatch_request=dispatch)
        snapshot_only=DispatchRequest.objects.create(organization=self.org,idempotency_key=uuid.uuid4(),
            fingerprint="b"*64,customer_name_snapshot="Legacy walk-in customer",
            location_name_snapshot="Counter",location_code_snapshot="COUNTER",created_by=self.user)

        foreign=Organization.objects.create(name="Delivery CSV foreign org")
        foreign_user=User.objects.create_user(username="delivery-csv-foreign",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=foreign,name="Parts",code_prefix="FPA")
        location=StockLocation.objects.create(organization=foreign,name="Private location",code="PRIVATE")
        customer=Party.objects.create(organization=foreign,kind=Party.Kind.CUSTOMER,name="Private delivery customer")
        product=create_product(organization=foreign,actor=foreign_user,category=category,name="Private delivery product",existing_code="PRIVATE-DEL")
        apply_stock_transaction(organization=foreign,actor=foreign_user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("2"))],reason="Opening",idempotency_key=uuid.uuid4())
        foreign_order=create_order(organization=foreign,actor=foreign_user,customer=customer,location=location,
            lines=[(product.pk,"2","1.00")])
        dispatch_order(organization=foreign,actor=foreign_user,order=foreign_order,idempotency_key=uuid.uuid4(),
            quantities={foreign_order.lines.get().pk:"1"})
        self.client.force_login(self.user)
        response=self.client.get(reverse("delivery_note_export"))
        self.assertTrue(response.streaming)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        raw=b"".join(response.streaming_content).decode("utf-8")
        rows=list(csv.DictReader(io.StringIO(raw)))
        self.assertEqual(len(rows),2)
        row=next(item for item in rows if item["record_id"]==str(dispatch.pk))
        legacy_row=next(item for item in rows if item["record_id"]==str(snapshot_only.pk))
        self.assertEqual(row["record_type"],"deliveries")
        self.assertEqual(row["record_id"],str(dispatch.pk))
        self.assertEqual(row["line_id"],str(dispatch_line.pk))
        self.assertEqual(row["status"],"dispatched")
        self.assertEqual(row["related_record_id"],str(order.pk))
        self.assertEqual(row["party_name"],"'@Customer")
        self.assertEqual(row["product_code"],self.product.primary_code)
        self.assertEqual(row["product_description"],"'=Packed description")
        self.assertEqual(row["quantity"],"1.250")
        self.assertIn("No price, currency, tax, or payment amount is stored.",row["price_note"])
        self.assertEqual(legacy_row["party_name"],"Legacy walk-in customer")
        self.assertEqual(legacy_row["location_name"],"Counter")
        self.assertEqual(legacy_row["related_record_id"],"")
        self.assertNotIn("Private delivery",raw)
        self.assertContains(self.client.get(reverse("order_list")),reverse("delivery_note_export"))

    def test_order_confirmation_is_a_tenant_scoped_read_only_print_document(self):
        order=self.order(5)
        line=order.lines.get()
        line.description="Saved confirmation description"
        line.save(update_fields=("description",))
        self.product.name="Renamed catalogue part"
        self.product.save(update_fields=("name","updated_at"))
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"2"})
        self.client.force_login(self.user)
        url=reverse("order_confirmation",args=(order.pk,))
        before=(StockMovement.objects.count(),StockBalance.objects.get(product=self.product,location=self.location).on_hand,
            order.stock_reservations.get().quantity_fulfilled,order.stock_reservations.get().open_quantity)
        response=self.client.get(url)
        self.assertEqual(response.status_code,200)
        self.assertIn("no-store",response["Cache-Control"])
        self.assertContains(response,"SALES ORDER CONFIRMATION")
        self.assertContains(response,"Saved confirmation description")
        self.assertNotContains(response,"Renamed catalogue part")
        self.assertContains(response,self.product.primary_code)
        self.assertContains(response,"5.000")
        self.assertContains(response,"2.000")
        self.assertContains(response,"3.000")
        self.assertContains(response,"Prices, currency, tax and payment terms are not shown")
        self.assertNotContains(response,"2.50")
        self.assertEqual((StockMovement.objects.count(),StockBalance.objects.get(product=self.product,location=self.location).on_hand,
            order.stock_reservations.get().quantity_fulfilled,order.stock_reservations.get().open_quantity),before)
        foreign=Organization.objects.create(name="Order confirmation foreign workspace")
        foreign_user=User.objects.create_user(username="foreign-order-confirmation",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        self.client.force_login(foreign_user)
        self.assertEqual(self.client.get(url).status_code,404)

    def test_repeat_order_prefills_for_review_and_only_reserves_on_valid_submit(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,
            name="Repeat order second item",existing_code="REPEAT-2")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",
            changes=[(self.location,Decimal("6"))],reason="Opening",idempotency_key=uuid.uuid4())
        source=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(self.product.pk,"2","4.25"),(second.pk,"1","8.50")])
        self.client.force_login(self.user)
        url=reverse("order_create")
        response=self.client.get(url,{"copy_from":source.pk})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,f"Prefilled from order #{source.pk}")
        initial=response.context["form"].initial
        self.assertEqual(initial["customer"],self.customer.pk)
        self.assertEqual(initial["location"],self.location.pk)
        self.assertEqual(initial["product"],self.product.pk)
        self.assertEqual(initial["quantity"],"2.000")
        self.assertEqual(initial["unit_price"],"4.25")
        self.assertEqual(initial["product_2"],second.pk)
        self.assertEqual(SalesOrder.objects.filter(organization=self.org).count(),1)
        self.assertEqual(StockReservation.objects.filter(organization=self.org).count(),2)

        copied={"copy_from":str(source.pk),"customer":str(self.customer.pk),"location":str(self.location.pk),
            "product":str(self.product.pk),"expected_unit":"each","quantity":"9","unit_price":"4.25",
            "product_2":str(second.pk),"expected_unit_2":"each","quantity_2":"1","unit_price_2":"8.50"}
        insufficient=self.client.post(url,copied)
        self.assertEqual(insufficient.status_code,200)
        self.assertTrue(insufficient.context["form"].non_field_errors())
        self.assertEqual(SalesOrder.objects.filter(organization=self.org).count(),1)
        self.assertEqual(StockReservation.objects.filter(organization=self.org).count(),2)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))

        copied["quantity"]="1"
        created=self.client.post(url,copied)
        self.assertEqual(created.status_code,302)
        repeat=SalesOrder.objects.filter(organization=self.org).exclude(pk=source.pk).get()
        self.assertEqual(repeat.customer_id,self.customer.pk)
        self.assertEqual(repeat.location_id,self.location.pk)
        self.assertEqual(repeat.lines.count(),2)
        self.assertEqual(repeat.lines.get(product=self.product).quantity,Decimal("1.000"))
        self.assertEqual(repeat.lines.get(product=self.product).unit_price,Decimal("4.25"))
        self.assertEqual(StockReservation.objects.filter(organization=self.org).count(),4)

        foreign=Organization.objects.create(name="Foreign repeat order workspace")
        foreign_user=User.objects.create_user(username="foreign-repeat-order",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        self.client.force_login(foreign_user)
        self.assertEqual(self.client.get(url,{"copy_from":source.pk}).status_code,404)

    def test_repeat_order_does_not_silently_omit_archived_source_items(self):
        source=self.order(2)
        self.product.is_archived=True
        self.product.save(update_fields=("is_archived","updated_at"))
        self.client.force_login(self.user)
        response=self.client.get(reverse("order_create"),{"copy_from":source.pk})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"No lines were silently omitted")
        self.assertNotIn("product",response.context["form"].initial)
        self.assertEqual(SalesOrder.objects.filter(organization=self.org).count(),1)

    def test_repeat_order_refuses_sources_with_inactive_customer_or_location(self):
        source=self.order(2)
        self.client.force_login(self.user)
        url=reverse("order_create")
        Party.objects.filter(pk=self.customer.pk).update(is_archived=True)
        archived_customer=self.client.get(url,{"copy_from":source.pk})
        self.assertContains(archived_customer,"No lines were silently omitted")
        self.assertFalse(archived_customer.context["form"].initial)
        Party.objects.filter(pk=self.customer.pk).update(is_archived=False)
        StockLocation.objects.filter(pk=self.location.pk).update(is_active=False)
        inactive_location=self.client.get(url,{"copy_from":source.pk})
        self.assertContains(inactive_location,"No lines were silently omitted")
        self.assertFalse(inactive_location.context["form"].initial)
        self.assertEqual(SalesOrder.objects.filter(organization=self.org).count(),1)

    def test_repeat_order_refuses_more_than_five_lines_without_truncating(self):
        products=[self.product]
        for index in range(5):
            product=create_product(organization=self.org,actor=self.user,category=self.product.category,
                name=f"Repeat limit item {index}",existing_code=f"RPT-LIMIT-{index}")
            apply_stock_transaction(organization=self.org,actor=self.user,product_id=product.pk,kind="receive",
                changes=[(self.location,Decimal("2"))],reason="Opening",idempotency_key=uuid.uuid4())
            products.append(product)
        source=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(product.pk,"1","1.00") for product in products])
        self.client.force_login(self.user)
        response=self.client.get(reverse("order_create"),{"copy_from":source.pk})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"more than five lines")
        self.assertFalse(response.context["form"].initial)
        self.assertEqual(source.lines.count(),6)
        self.assertEqual(SalesOrder.objects.filter(organization=self.org).count(),1)

    def test_final_dispatch_replay_and_adjustment_reservation_guard(self):
        order=self.order(); line=order.lines.get(); key=uuid.uuid4()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,quantities={line.pk:"5"})
        self.assertEqual(dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,quantities={line.pk:"5"}),[])
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("5.000"))
        order2=self.order(4)
        with self.assertRaises(InsufficientStock):
            apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="adjust",changes=[(self.location,Decimal("-2"))],reason="Count correction",idempotency_key=uuid.uuid4())

    def test_cancel_releases_reservation_and_duplicate_product_rejected(self):
        order=self.order()
        cancel_order(organization=self.org,actor=self.user,order=order)
        self.assertEqual(order.stock_reservations.get().open_quantity,Decimal("0"))
        with self.assertRaises(CommerceError):
            create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(str(self.product.pk),"1","2"),(self.product.pk,"1","3")])

    def test_amounts_are_bounded_by_decimal_storage_precision(self):
        with self.assertRaises(CommerceError): self.order("1000000000000000")
        with self.assertRaises(CommerceError): create_quote(organization=self.org,actor=self.user,customer=self.customer,lines=[(self.product.pk,"1","10000000000000000.00")])

    def test_sales_and_purchase_lines_keep_product_description_snapshot(self):
        direct=self.order(2)
        quote=create_quote(organization=self.org,actor=self.user,customer=self.customer,lines=[(self.product.pk,"1","2.50")])
        accept_quote(organization=self.org,actor=self.user,quote=quote)
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"3")])
        self.product.name="Renamed filter"; self.product.save(update_fields=("name",))
        converted=convert_quote_to_order(organization=self.org,actor=self.user,quote=quote,location=self.location)
        self.assertEqual(direct.lines.get().description,"Filter")
        self.assertEqual(po.lines.get().description,"Filter")
        self.assertEqual(quote.lines.get().description,"Filter")
        self.assertEqual(converted.lines.get().description,"Filter")

    def test_operations_report_is_tenant_scoped_and_uses_live_operational_data(self):
        order=self.order(2)
        quote=create_quote(organization=self.org,actor=self.user,customer=self.customer,lines=[(self.product.pk,"1","3.00")])
        from .services import create_purchase_order
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"4")])
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        boxed=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Boxed item",existing_code="BOX-REPORT",unit="box")
        boxed_po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(boxed.pk,"2")])
        approve_purchase_order(organization=self.org,actor=self.user,order=boxed_po)
        foreign=Organization.objects.create(name="Other report tenant")
        other_user=User.objects.create_user(username="report-other",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=foreign,role=Membership.Role.OWNER)
        other_location=StockLocation.objects.create(organization=foreign,name="Private location",code="PRIVATE")
        other_category=Category.objects.create(organization=foreign,name="Other",code_prefix="OTH")
        other_product=create_product(organization=foreign,actor=other_user,category=other_category,name="Other item")
        apply_stock_transaction(organization=foreign,actor=other_user,product_id=other_product.pk,kind="receive",changes=[(other_location,Decimal("900"))],reason="Private",idempotency_key=uuid.uuid4())
        other_customer=Party.objects.create(organization=foreign,kind=Party.Kind.CUSTOMER,name="Private customer")
        create_order(organization=foreign,actor=other_user,customer=other_customer,location=other_location,lines=[(other_product.pk,"1","999.00")])
        report=operational_report(self.org,7)
        self.assertEqual(report["order_count"],1)
        self.assertEqual(report["order_totals"]["open"],Decimal("5.00"))
        self.assertEqual(report["quote_status"][0]["status"],"draft")
        self.assertEqual(report["quote_status"][0]["count"],1)
        self.assertEqual(report["quote_status"][0]["status_display"],"Draft")
        self.assertEqual([row["location"].name for row in report["locations"]],["Main"])
        self.assertEqual(report["locations"][0]["on_hand"],Decimal("10.000"))
        self.assertEqual(report["movement_summary"][0]["net_quantity"],Decimal("10.000"))
        self.assertEqual(report["movement_summary"][0]["kind_display"],"Receive")
        self.assertEqual(report["movement_summary"][0]["product__unit"],"each")
        self.assertEqual(report["approved_po_count"],2)
        self.assertEqual(report["approved_inbound_line_count"],2)
        self.assertEqual(report["approved_inbound_by_unit"],[
            {"product__unit":"box","line_count":1,"remaining_quantity":Decimal("2.000")},
            {"product__unit":"each","line_count":1,"remaining_quantity":Decimal("4.000")},
        ])
        self.client.force_login(self.user)
        response=self.client.get(reverse("operations_report"),{"days":"7"})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["days"],7)
        self.assertEqual(response.context["order_count"],1)
        self.assertContains(response,"Remaining quantities are grouped by each product's configured unit")
        self.assertEqual(self.client.get(reverse("operations_report"),{"days":"999"}).context["days"],30)
        self.assertEqual(self.client.get(reverse("operations_report"),{"days":"abc"}).context["days"],30)

    def test_operations_report_flags_positive_stock_with_no_issue_in_window(self):
        product=create_product(organization=self.org,actor=self.user,category=self.product.category,
            name="Recently issued item",existing_code="ISSUED-1")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=product.pk,kind="receive",
            changes=[(self.location,Decimal("4"))],reason="Opening",idempotency_key=uuid.uuid4())
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=product.pk,kind="issue",
            changes=[(self.location,Decimal("-1"))],reason="Manual issue",idempotency_key=uuid.uuid4())
        report=operational_report(self.org,30)
        candidates={item.name:item for item in report["no_issue_stock_products"]}
        self.assertEqual(report["no_issue_stock_count"],1)
        self.assertIn(self.product.name,candidates)
        self.assertNotIn(product.name,candidates)
        self.assertEqual(candidates[self.product.name].on_hand_total,Decimal("10.000"))
        self.assertIsNone(candidates[self.product.name].last_issue_at)
        self.client.force_login(self.user)
        response=self.client.get(reverse("operations_report"),{"days":"30"})
        self.assertContains(response,"Products with no recorded issue")
        self.assertContains(response,"No issue recorded")
        self.assertNotContains(response,"Recently issued item")
        csv_response=self.client.get(reverse("operations_report_export"),{"days":"30"})
        self.assertIn("No recorded issue,",csv_response.content.decode("utf-8"))
        self.assertIn(self.product.primary_code,csv_response.content.decode("utf-8"))

    def test_operations_report_separates_saved_sales_dispatch_from_other_stock_issues(self):
        order=self.order(3)
        line=order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"1.5"})
        box_product=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Filter case",unit="box")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=box_product.pk,kind="receive",
            changes=[(self.location,Decimal("2"))],reason="Opening boxes",idempotency_key=uuid.uuid4())
        box_order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(box_product.pk,"1","8.00")])
        box_line=box_order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=box_order,idempotency_key=uuid.uuid4(),quantities={box_line.pk:"0.5"})
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="issue",
            changes=[(self.location,Decimal("-2"))],reason="Manual stock issue",idempotency_key=uuid.uuid4())
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=box_product.pk,kind="issue",
            changes=[(self.location,Decimal("-1"))],reason="Manual box issue",idempotency_key=uuid.uuid4())
        report=operational_report(self.org,7)
        self.assertEqual(report["durable_dispatch_count"],2)
        self.assertEqual(report["durable_dispatch_line_count"],2)
        self.assertEqual(report["durable_dispatch_by_unit"],[
            {"sales_order_line__product__unit":"box","line_count":1,"quantity":Decimal("0.500")},
            {"sales_order_line__product__unit":"each","line_count":1,"quantity":Decimal("1.500")},
        ])
        self.assertEqual(report["unlinked_issue_by_unit"],[
            {"product__unit":"box","movement_count":1,"quantity":Decimal("1.000")},
            {"product__unit":"each","movement_count":1,"quantity":Decimal("2.000")},
        ])
        net_movement_by_unit={(row["kind"],row["product__unit"]):row["net_quantity"] for row in report["movement_summary"]}
        self.assertEqual(net_movement_by_unit[(StockMovement.Kind.RECEIVE,"box")],Decimal("2.000"))
        self.assertEqual(net_movement_by_unit[(StockMovement.Kind.RECEIVE,"each")],Decimal("10.000"))
        self.client.force_login(self.user)
        response=self.client.get(reverse("operations_report"),{"days":"7"})
        self.assertContains(response,"Saved dispatched quantities")
        self.assertContains(response,"Stock issues without saved dispatch details")
        self.assertContains(response,"Product unit")
        self.assertContains(response,"Older dispatches")
        self.assertContains(response,"Historical records do not snapshot unit changes")
        exported=self.client.get(reverse("operations_report_export"),{"days":"7"}).content.decode("utf-8")
        self.assertIn("dispatched quantity,box,saved_lines,1,quantity,0.5",exported)
        self.assertIn("dispatched quantity,each,saved_lines,1,quantity,1.5",exported)
        self.assertIn("Stock issues without durable dispatch details,box,movements,1,quantity,1",exported)
        self.assertIn("historical unit changes are not snapshotted",exported)

    def test_operations_report_csv_is_tenant_scoped_and_formula_safe(self):
        StockLocation.objects.create(organization=self.org,name='=HYPERLINK("https://bad")',code="FORMULA")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="issue",changes=[(self.location,Decimal("-2"))],reason="Sale",idempotency_key=uuid.uuid4())
        foreign=Organization.objects.create(name="Private report data")
        StockLocation.objects.create(organization=foreign,name="Private Location",code="PRIVATE")
        self.client.force_login(self.user)
        response=self.client.get(reverse("operations_report_export"),{"days":"7"})
        body=response.content.decode("utf-8")
        self.assertEqual(response.status_code,200)
        self.assertIn("text/csv",response["Content-Type"])
        self.assertIn("Last 7 days",body)
        self.assertIn("'=HYPERLINK",body)
        self.assertIn(",net_quantity,-2",body)
        self.assertNotIn("Private Location",body)

    def test_partial_return_is_capped_by_dispatched_quantity_and_only_inspected_stock_reenters(self):
        order=self.order(5); line=order.lines.get(); dispatch_key=uuid.uuid4()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=dispatch_key,quantities={line.pk:"2"})
        key=uuid.uuid4()
        record,created=create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=line.pk,quantity="2",reason="Customer returned two",idempotency_key=key)
        self.assertTrue(created)
        replay,replayed=create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=line.pk,quantity="2",reason="Customer returned two",idempotency_key=key)
        self.assertFalse(replayed); self.assertEqual(record.pk,replay.pk)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("8.000"))
        with self.assertRaises(CommerceError):
            create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=line.pk,quantity="0.001",reason="Over cap",idempotency_key=uuid.uuid4())
        reviewed=approve_sales_return(organization=self.org,actor=self.user,return_id=record.pk,restock_quantity="1.5")
        self.assertEqual(reviewed.status,SalesReturn.Status.ACCEPTED)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("9.500"))
        line_record=record.lines.get()
        self.assertEqual(line_record.restock_quantity,Decimal("1.500"))
        self.assertIsNotNone(line_record.stock_transaction_id)
        with self.assertRaises(CommerceError):
            approve_sales_return(organization=self.org,actor=self.user,return_id=record.pk,restock_quantity="1.5")

    def test_pending_and_rejected_returns_continue_to_reserve_dispatched_allowance(self):
        order=self.order(5); order_line=order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={order_line.pk:"2"})
        pending,_=create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=order_line.pk,quantity="2",reason="Inspection",idempotency_key=uuid.uuid4())
        with self.assertRaises(CommerceError):
            create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=order_line.pk,quantity="0.1",reason="Too much",idempotency_key=uuid.uuid4())
        reject_sales_return(organization=self.org,actor=self.user,return_id=pending.pk)
        with self.assertRaises(CommerceError):
            create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=order_line.pk,quantity="0.001",reason="Duplicate physical goods",idempotency_key=uuid.uuid4())
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("8.000"))

    def test_return_form_only_offers_lines_that_have_actually_shipped(self):
        from .forms import SalesReturnForm
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second item")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",changes=[(self.location,Decimal("2"))],reason="Opening",idempotency_key=uuid.uuid4())
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"2","1.00"),(second.pk,"2","1.00")])
        first,undispatched=order.lines.order_by("pk")
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={first.pk:"1"})
        form=SalesReturnForm(organization=self.org,initial={"order":order.pk})
        self.assertEqual(list(form.fields["order_line"].queryset.values_list("pk",flat=True)),[first.pk])

    def test_return_views_complete_customer_flow_and_scope_tenant(self):
        order=self.order(2); line=order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"1"})
        self.client.force_login(self.user)
        response=self.client.post(reverse("sales_return_create"),{"order":order.pk,"order_line":line.pk,"quantity":"1","reason":"Wrong item","idempotency_key":str(uuid.uuid4())})
        self.assertEqual(response.status_code,302)
        record=SalesReturn.objects.get()
        self.assertEqual(self.client.get(reverse("sales_return_detail",args=[record.pk])).status_code,200)
        response=self.client.post(reverse("sales_return_detail",args=[record.pk]),{"action":"approve","restock_quantity":"0.5"})
        self.assertEqual(response.status_code,302)
        self.assertEqual(SalesReturn.objects.get().status,SalesReturn.Status.ACCEPTED)
        other=Organization.objects.create(name="Other returns")
        other_user=User.objects.create_user(username="returns-other",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        foreign=Client()
        foreign.force_login(other_user)
        self.assertEqual(foreign.get(reverse("sales_return_detail",args=[record.pk])).status_code,404)

    def test_supplier_return_caps_to_received_amount_and_changes_stock_only_on_dispatch(self):
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"5")])
        po_line=po.lines.get()
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=uuid.uuid4(),quantities={po_line.pk:"3"})
        starting=StockBalance.objects.get(product=self.product,location=self.location).on_hand
        key=uuid.uuid4()
        record,created=create_supplier_return(organization=self.org,actor=self.user,purchase_order_line_id=po_line.pk,quantity="2",reason="Wrong specification",idempotency_key=key)
        self.assertTrue(created)
        replay,replayed=create_supplier_return(organization=self.org,actor=self.user,purchase_order_line_id=po_line.pk,quantity="2",reason="Wrong specification",idempotency_key=key)
        self.assertFalse(replayed); self.assertEqual(record.pk,replay.pk)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,starting)
        with self.assertRaisesMessage(CommerceError,"exceeds received stock"):
            create_supplier_return(organization=self.org,actor=self.user,purchase_order_line_id=po_line.pk,quantity="1.001",reason="Over received quantity",idempotency_key=uuid.uuid4())
        dispatched=dispatch_supplier_return(organization=self.org,actor=self.user,return_id=record.pk)
        self.assertEqual(dispatched.status,SupplierReturn.Status.DISPATCHED)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,starting-Decimal("2.000"))
        self.assertEqual(record.lines.get().stock_transaction.kind,"issue")
        with self.assertRaisesMessage(CommerceError,"Only a return awaiting dispatch"):
            dispatch_supplier_return(organization=self.org,actor=self.user,return_id=record.pk)

    def test_supplier_return_views_show_dispatch_action_and_are_tenant_scoped(self):
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"2")])
        po_line=po.lines.get(); approve_purchase_order(organization=self.org,actor=self.user,order=po)
        receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=uuid.uuid4(),quantities={po_line.pk:"1"})
        record,_=create_supplier_return(organization=self.org,actor=self.user,purchase_order_line_id=po_line.pk,quantity="1",reason="Damaged",idempotency_key=uuid.uuid4())
        from .forms import SupplierReturnForm
        self.assertFalse(SupplierReturnForm(organization=self.org).fields["purchase_order_line"].queryset.exists())
        staff=User.objects.create_user(username="supplier-return-staff",password="test-pass-12345")
        Membership.objects.create(organization=self.org,user=staff,role=Membership.Role.STAFF)
        staff_client=Client(); staff_client.force_login(staff)
        self.assertEqual(staff_client.post(reverse("supplier_return_detail",args=[record.pk]),{"action":"dispatch"}).status_code,403)
        self.assertEqual(SupplierReturn.objects.get(pk=record.pk).status,SupplierReturn.Status.PENDING)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("supplier_return_list")),"aria-current=\"page\">Supplier returns")
        self.assertContains(self.client.get(reverse("supplier_return_detail",args=[record.pk])),"Confirm physical dispatch")
        response=self.client.post(reverse("supplier_return_detail",args=[record.pk]),{"action":"dispatch"})
        self.assertEqual(response.status_code,302)
        other=Organization.objects.create(name="Other supplier returns")
        other_user=User.objects.create_user(username="supplier-return-other",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        foreign=Client(); foreign.force_login(other_user)
        self.assertEqual(foreign.get(reverse("supplier_return_detail",args=[record.pk])).status_code,404)

    def test_cross_tenant_customer_and_member_are_denied(self):
        foreign=Party.objects.create(organization=Organization.objects.create(name="Foreign"),kind=Party.Kind.CUSTOMER,name="Foreign")
        with self.assertRaises(CommerceError):
            create_order(organization=self.org,actor=self.user,customer=foreign,location=self.location,lines=[(self.product.pk,"1","2")])

    def test_quote_has_no_stock_effect_until_acceptance_and_conversion(self):
        quote=create_quote(organization=self.org,actor=self.user,customer=self.customer,lines=[(self.product.pk,"3","4.20")])
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))
        self.assertFalse(StockReservation.objects.exists())
        accept_quote(organization=self.org,actor=self.user,quote=quote)
        self.assertFalse(StockReservation.objects.exists())
        order=convert_quote_to_order(organization=self.org,actor=self.user,quote=quote,location=self.location)
        self.assertEqual(order.source_quote_id,quote.pk)
        self.assertEqual(order.stock_reservations.get().open_quantity,Decimal("3"))
        with self.assertRaises(CommerceError): convert_quote_to_order(organization=self.org,actor=self.user,quote=quote,location=self.location)

    def test_purchase_receipt_requires_approval_and_is_idempotent(self):
        po=PurchaseOrder.objects.create(organization=self.org,supplier=self.supplier,location=self.location,created_by=self.user)
        line=PurchaseOrderLine.objects.create(order=po,product=self.product,quantity=Decimal("4"))
        with self.assertRaises(CommerceError): receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=uuid.uuid4(),quantities={line.pk:"2"})
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        key=uuid.uuid4(); receipt,created=receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=key,quantities={line.pk:"2"})
        replay,replayed=receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=key,quantities={line.pk:"2"})
        self.assertTrue(created); self.assertFalse(replayed); self.assertEqual(receipt.pk,replay.pk)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("12.000"))
        self.assertEqual(line.__class__.objects.get(pk=line.pk).quantity_received,Decimal("2"))

    def test_purchase_order_print_document_is_tenant_scoped_and_states_missing_pricing(self):
        from .models import SupplierProductCode
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(self.product.pk,"4")])
        other_supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Other supplier")
        SupplierProductCode.objects.create(organization=self.org,supplier=self.supplier,product=self.product,code="SUPPLIER-4")
        SupplierProductCode.objects.create(organization=self.org,supplier=other_supplier,product=self.product,code="OTHER-4")
        line=po.lines.get()
        line.description="Supplier filter reference"
        line.save(update_fields=("description",))
        self.client.force_login(self.user)
        response=self.client.get(reverse("purchase_order_document",args=(po.pk,)))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        self.assertEqual(response["X-Content-Type-Options"],"nosniff")
        self.assertContains(response,"Purchase order")
        self.assertContains(response,self.org.name)
        self.assertContains(response,"Supplier filter reference")
        self.assertContains(response,self.product.primary_code)
        self.assertContains(response,"SUPPLIER-4")
        self.assertNotContains(response,"OTHER-4")
        self.assertContains(response,"each")
        self.assertContains(response,"Pricing is not included")
        self.assertContains(response,"Print / save as PDF")
        other=Organization.objects.create(name="Different tenant")
        other_user=User.objects.create_user(username="other-po-document",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("purchase_order_document",args=(po.pk,))).status_code,404)

    def test_quote_print_document_calculates_entered_amounts_without_currency_or_tax(self):
        quote=create_quote(organization=self.org,actor=self.user,customer=self.customer,
            lines=[(self.product.pk,"2","3.75")])
        self.client.force_login(self.user)
        response=self.client.get(reverse("quote_document",args=(quote.pk,)))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        self.assertContains(response,self.org.name)
        self.assertContains(response,self.customer.name)
        self.assertContains(response,self.product.primary_code)
        self.assertContains(response,"7.50")
        self.assertContains(response,"Currency and tax are not configured")
        self.assertContains(response,"does not send or accept the quote")
        other=Organization.objects.create(name="Other quote tenant")
        other_user=User.objects.create_user(username="other-quote-document",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=other,role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(reverse("quote_document",args=(quote.pk,))).status_code,404)

    def test_sales_pages_are_tenant_scoped_and_create_workflow(self):
        self.client.force_login(self.user)
        response=self.client.get("/commerce/customers/")
        self.assertEqual(response.status_code,200)
        response=self.client.post("/commerce/customers/new/",{"name":"Web Customer","email":"buyer@example.com","phone":"123"})
        self.assertEqual(response.status_code,302)
        customer=Party.objects.get(name="Web Customer",organization=self.org)
        response=self.client.post("/commerce/orders/new/",{"customer":customer.pk,"location":self.location.pk,"product":self.product.pk,"expected_unit":"each","quantity":"1","unit_price":"4.25"})
        self.assertEqual(response.status_code,302)
        order=SalesOrder.objects.get(customer=customer)
        self.assertEqual(order.stock_reservations.get().open_quantity,Decimal("1"))
        self.assertEqual(self.client.get(f"/commerce/orders/{order.pk}/").status_code,200)
        self.assertEqual(self.client.post(f"/commerce/orders/{order.pk+999}/lines/1/dispatch/",{}).status_code,404)

    def test_quote_and_purchase_forms_accept_multiple_distinct_lines(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Pump")
        self.client.force_login(self.user)
        response=self.client.post("/commerce/quotes/new/",{"customer":self.customer.pk,"product":self.product.pk,"expected_unit":"each","quantity":"2","unit_price":"3.25","product_2":second.pk,"expected_unit_2":"each","quantity_2":"4","unit_price_2":"7.50"})
        self.assertEqual(response.status_code,302)
        quote=Quote.objects.get(customer=self.customer)
        self.assertEqual(quote.lines.count(),2)
        response=self.client.post("/commerce/purchases/new/",{"supplier":self.supplier.pk,"location":self.location.pk,"product":self.product.pk,"expected_unit":"each","quantity":"3","product_2":second.pk,"expected_unit_2":"each","quantity_2":"6"})
        self.assertEqual(response.status_code,302)
        po=PurchaseOrder.objects.get(supplier=self.supplier)
        self.assertEqual(po.lines.count(),2)

    def test_fresh_tenant_can_manage_supplier_and_complete_purchase_receipt(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/commerce/suppliers/").status_code,200)
        response=self.client.post("/commerce/suppliers/new/",{"name":"Local Parts","email":"orders@local.test","phone":"123"})
        self.assertEqual(response.status_code,302)
        supplier=Party.objects.get(organization=self.org,kind=Party.Kind.SUPPLIER,name="Local Parts")
        response=self.client.post("/commerce/purchases/new/",{"supplier":supplier.pk,"location":self.location.pk,"product":self.product.pk,"expected_unit":"each","quantity":"3"})
        self.assertEqual(response.status_code,302)
        po=PurchaseOrder.objects.get(supplier=supplier)
        line=po.lines.get()
        self.client.post(f"/commerce/purchases/{po.pk}/approve/")
        response=self.client.post(f"/commerce/purchases/{po.pk}/lines/{line.pk}/receive/",{"quantity":"2","idempotency_key":uuid.uuid4()})
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("12.000"))

    def test_party_duplicate_is_shown_as_form_error_and_archived_records_restore(self):
        self.client.force_login(self.user)
        self.client.post("/commerce/customers/new/",{"name":"Repeat Customer","email":"a@example.test","phone":""})
        duplicate=self.client.post("/commerce/customers/new/",{"name":"repeat customer","email":"b@example.test","phone":""})
        self.assertEqual(duplicate.status_code,200)
        self.assertIn("name",duplicate.context["form"].errors)
        customer=Party.objects.get(organization=self.org,kind=Party.Kind.CUSTOMER,name="Repeat Customer")
        self.client.post(f"/commerce/customers/{customer.pk}/archive/")
        customer.refresh_from_db(); self.assertTrue(customer.is_archived)
        self.assertEqual(self.client.get("/commerce/customers/").status_code,200)
        self.client.post(f"/commerce/customers/{customer.pk}/restore/")
        customer.refresh_from_db(); self.assertFalse(customer.is_archived)

    def test_party_name_uniqueness_is_case_insensitive_in_database(self):
        Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Parts Co")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="parts co")

    def test_customer_directory_search_and_pagination_are_tenant_scoped(self):
        for index in range(51):
            Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name=f"Account {index:02d}")
        self.client.force_login(self.user)
        first=self.client.get(reverse("customer_list"))
        self.assertEqual(len(first.context["parties"]),50)
        self.assertIn("page=2",first.context["next_url"])
        second=self.client.get(reverse("customer_list"),{"page":"2"})
        self.assertEqual(len(second.context["parties"]),2)
        response=self.client.get(reverse("customer_list"),{"q":"Customer"})
        self.assertEqual([party.name for party in response.context["parties"]],["Customer"])

    def test_party_directory_export_is_tenant_scoped_includes_archived_and_neutralizes_formulas(self):
        archived=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="=WEBSERVICE(1)",email="+vendor@example.test",phone="@contact")
        archived.is_archived=True; archived.save(update_fields=("is_archived",))
        Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Do not include")
        foreign=Organization.objects.create(name="Outside")
        Party.objects.create(organization=foreign,kind=Party.Kind.SUPPLIER,name="Private supplier")
        rows=list(csv.reader(io.StringIO(party_directory_csv(self.org,Party.Kind.SUPPLIER))))
        self.assertEqual(rows[0],["name","email","phone","status"])
        self.assertIn(["'=WEBSERVICE(1)","'+vendor@example.test","'@contact","archived"],rows[1:])
        self.client.force_login(self.user)
        response=self.client.get(reverse("supplier_export"))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Content-Type"],"text/csv; charset=utf-8")
        self.assertIn("attachment",response["Content-Disposition"])
        self.assertEqual(response["X-Content-Type-Options"],"nosniff")
        self.assertNotContains(response,"Private supplier")
        self.assertNotContains(response,"Do not include")
        self.assertContains(self.client.get(reverse("customer_export")),"Do not include")

    def test_party_csv_import_previews_then_atomically_imports_and_clears_staged_pii(self):
        content=("name,email,phone,status\nNew supplier,ops@example.test,+27123456789,active\nOld supplier,,555,archived\n").encode()
        batch=create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.SUPPLIER,content=content,file_name="directory.csv")
        self.assertEqual(len(batch.rows),2)
        self.assertTrue(all(not row["errors"] for row in batch.rows))
        self.assertFalse(Party.objects.filter(organization=self.org,name="New supplier").exists())
        batch,created=commit_party_import(organization=self.org,actor=self.user,batch_id=batch.pk)
        self.assertTrue(created)
        self.assertEqual(batch.status,PartyImportBatch.Status.COMPLETED)
        self.assertEqual(batch.rows,[])
        self.assertEqual(Party.objects.get(organization=self.org,name="New supplier").email,"ops@example.test")
        self.assertTrue(Party.objects.get(organization=self.org,name="Old supplier").is_archived)
        batch,created=commit_party_import(organization=self.org,actor=self.user,batch_id=batch.pk)
        self.assertFalse(created)
        self.assertEqual(Party.objects.filter(organization=self.org,name="New supplier").count(),1)

    def test_party_csv_import_blocks_existing_and_in_file_duplicates_without_partial_create(self):
        content=("name,email,phone,status\nFresh supplier,,,active\nSupplier,,,archived\nAnother supplier,,,active\nAnother Supplier,,,active\n").encode()
        batch=create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.SUPPLIER,content=content,file_name="duplicates.csv")
        self.assertEqual(sum(bool(row["errors"]) for row in batch.rows),2)
        with self.assertRaises(CommerceError):
            commit_party_import(organization=self.org,actor=self.user,batch_id=batch.pk)
        self.assertFalse(Party.objects.filter(organization=self.org,name="Fresh supplier").exists())
        self.assertEqual(Party.objects.filter(organization=self.org,kind=Party.Kind.SUPPLIER).count(),1)

    def test_party_csv_import_rejects_wrong_schema_foreign_batch_and_discard(self):
        with self.assertRaises(CommerceError):
            create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.CUSTOMER,content=b"name,email\nAlice,a@example.test\n",file_name="wrong.csv")
        foreign=Organization.objects.create(name="Private imports")
        foreign_user=User.objects.create_user(username="foreign-import-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        batch=create_party_import_preview(organization=foreign,actor=foreign_user,kind=Party.Kind.CUSTOMER,
            content=b"name,email,phone,status\nPrivate customer,,,active\n",file_name="private.csv")
        with self.assertRaises(CommerceError):
            commit_party_import(organization=self.org,actor=self.user,batch_id=batch.pk)
        from .party_imports import discard_party_import
        batch=discard_party_import(organization=foreign,actor=foreign_user,batch_id=batch.pk)
        self.assertEqual(batch.status,PartyImportBatch.Status.DISCARDED)
        self.assertEqual(batch.rows,[])

    def test_party_csv_import_validates_email_and_caps_contact_rows(self):
        invalid=create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.CUSTOMER,
            content=b"name,email,phone,status\nBad address,not-an-email,,active\n",file_name="bad-contact.csv")
        self.assertTrue(invalid.rows[0]["errors"])
        with self.assertRaises(CommerceError):
            commit_party_import(organization=self.org,actor=self.user,batch_id=invalid.pk)
        rows="".join(f"Customer {index},,,active\n" for index in range(501))
        with self.assertRaises(CommerceError):
            create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.CUSTOMER,
                content=("name,email,phone,status\n"+rows).encode(),file_name="too-many.csv")

    def test_supplier_import_screen_completes_preview_and_commit_workflow(self):
        self.client.force_login(self.user)
        upload=SimpleUploadedFile("supplier-list.csv",b"name,email,phone,status\nImported supplier,supply@example.test,555,active\n",content_type="text/csv")
        response=self.client.post(reverse("supplier_import"),{"file":upload})
        self.assertEqual(response.status_code,302)
        batch=PartyImportBatch.objects.get(organization=self.org,kind=Party.Kind.SUPPLIER)
        self.assertRedirects(response,reverse("party_import_detail",args=(batch.pk,)))
        self.assertContains(self.client.get(reverse("party_import_detail",args=(batch.pk,))),"Imported supplier")
        response=self.client.post(reverse("party_import_commit",args=(batch.pk,)))
        self.assertRedirects(response,reverse("party_import_detail",args=(batch.pk,)))
        self.assertContains(self.client.get(reverse("party_import_detail",args=(batch.pk,))),"Import completed")
        self.assertTrue(Party.objects.filter(organization=self.org,kind=Party.Kind.SUPPLIER,name="Imported supplier").exists())

    def test_contact_import_upload_rejects_files_over_five_megabytes_before_parsing(self):
        from .party_imports import MAX_PARTY_IMPORT_BYTES
        self.client.force_login(self.user)
        content=b"name,email,phone,status\n"+b"x"*(MAX_PARTY_IMPORT_BYTES)
        upload=SimpleUploadedFile("oversized.csv",content,content_type="text/csv")
        response=self.client.post(reverse("customer_import"),{"file":upload})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"no larger than 5 MB")
        self.assertFalse(PartyImportBatch.objects.exists())

    def test_expired_contact_previews_are_cleared_and_cannot_be_committed(self):
        from datetime import timedelta
        from django.utils import timezone
        content=b"name,email,phone,status\nExpired contact,,,active\n"
        batch=create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.CUSTOMER,content=content,file_name="expired.csv")
        batch.expires_at=timezone.now()-timedelta(seconds=1); batch.save(update_fields=("expires_at",))
        batch,created=commit_party_import(organization=self.org,actor=self.user,batch_id=batch.pk)
        self.assertFalse(created)
        self.assertEqual(batch.status,PartyImportBatch.Status.EXPIRED)
        self.assertEqual(batch.rows,[])
        self.assertFalse(Party.objects.filter(organization=self.org,name="Expired contact").exists())

        batch=create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.CUSTOMER,content=content,file_name="purge.csv")
        batch.expires_at=timezone.now()-timedelta(seconds=1); batch.save(update_fields=("expires_at",))
        output=io.StringIO(); call_command("purge_expired_party_imports",dry_run=True,stdout=output)
        self.assertIn("would be cleared",output.getvalue())
        batch.refresh_from_db(); self.assertEqual(batch.status,PartyImportBatch.Status.PREVIEW)
        call_command("purge_expired_party_imports",stdout=io.StringIO())
        batch.refresh_from_db(); self.assertEqual(batch.status,PartyImportBatch.Status.EXPIRED)
        self.assertEqual(batch.rows,[])

    def test_reorder_suggestion_prefills_a_reviewable_draft_purchase_order(self):
        from inventory.models import ReorderRule
        self.client.force_login(self.user)
        ProductSupplierPreference.objects.create(product=self.product,supplier=self.supplier)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        page=self.client.get(reverse("reorder_list"))
        self.assertEqual(page.status_code,200)
        suggestion=page.context["recommendations"][0]
        response=self.client.get(reverse("purchase_order_create"),{"suggestion":suggestion["suggestion_token"]})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["form"]["product"].value(),self.product.pk)
        self.assertEqual(response.context["form"]["location"].value(),self.location.pk)
        self.assertEqual(response.context["form"]["quantity"].value(),suggestion["suggested_quantity"])
        self.assertEqual(response.context["form"]["supplier"].value(),self.supplier.pk)
        response=self.client.post(reverse("purchase_order_create"),{
            "supplier":self.supplier.pk,"location":self.location.pk,"product":self.product.pk,"expected_unit":"each",
            "quantity":str(suggestion["suggested_quantity"]),"suggestion_token":suggestion["suggestion_token"],
        })
        self.assertEqual(response.status_code,302)
        line=PurchaseOrder.objects.get().lines.get()
        self.assertEqual(line.reorder_rule_id,suggestion["rule"].pk)
        self.assertEqual(line.suggested_quantity,suggestion["suggested_quantity"])
        self.assertEqual(line.suggested_position,suggestion["inventory_position"])
        self.assertEqual(line.order.status,PurchaseOrder.Status.DRAFT)
        with self.assertRaisesMessage(CommerceError,"already in a draft purchase order"):
            create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
                lines=[(self.product.pk,suggestion["suggested_quantity"])],suggestion_token=suggestion["suggestion_token"])

    def test_selected_reorder_suggestions_prefill_one_multi_line_draft(self):
        from inventory.models import ReorderRule
        self.client.force_login(self.user)
        other_product=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second stocked part")
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        ReorderRule.objects.create(organization=self.org,product=other_product,location=self.location,reorder_point=1,target_level=4)
        page=self.client.get(reverse("reorder_list"))
        self.assertEqual(len(page.context["recommendations"]),2)
        suggestions=page.context["recommendations"]
        response=self.client.post(reverse("purchase_order_from_suggestions"),{
            "suggestion_tokens":[item["suggestion_token"] for item in suggestions],
        })
        self.assertEqual(response.status_code,302)
        self.assertIn(reverse("purchase_order_create"),response.url)
        token=parse_qs(urlsplit(response.url).query)["suggestion"][0]
        response=self.client.get(reverse("purchase_order_create"),{"suggestion":token})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["form"]["product"].value(),self.product.pk)
        self.assertEqual(response.context["form"]["product_2"].value(),other_product.pk)
        self.assertEqual(response.context["form"]["quantity"].value(),suggestions[0]["suggested_quantity"])
        response=self.client.post(reverse("purchase_order_create"),{
            "supplier":self.supplier.pk,"location":self.location.pk,
            "product":self.product.pk,"expected_unit":"each","quantity":str(suggestions[0]["suggested_quantity"]),
            "product_2":other_product.pk,"expected_unit_2":"each","quantity_2":str(suggestions[1]["suggested_quantity"]),
            "suggestion_token":token,
        })
        self.assertEqual(response.status_code,302)
        order=PurchaseOrder.objects.get()
        lines=list(order.lines.order_by("product_id"))
        self.assertEqual(len(lines),2)
        self.assertEqual({line.reorder_rule_id for line in lines},{item["rule"].pk for item in suggestions})

    def test_preferred_replenishment_automation_groups_safe_drafts_and_skips_missing_or_existing(self):
        from inventory.models import ReorderRule
        grouped=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second preferred part")
        manual=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Manual supplier part")
        ProductSupplierPreference.objects.create(product=self.product,supplier=self.supplier)
        ProductSupplierPreference.objects.create(product=grouped,supplier=self.supplier)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        ReorderRule.objects.create(organization=self.org,product=grouped,location=self.location,reorder_point=1,target_level=4)
        ReorderRule.objects.create(organization=self.org,product=manual,location=self.location,reorder_point=1,target_level=4)
        movements_before=StockMovement.objects.filter(organization=self.org).count()

        self.client.force_login(self.user)
        page=self.client.get(reverse("reorder_list"))
        self.assertContains(page,"Prepare drafts for preferred suppliers (2)")
        response=self.client.post(reverse("purchase_order_prepare_preferred_drafts"))
        self.assertRedirects(response,reverse("reorder_list"))
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.DRAFT).count(),1)
        order=PurchaseOrder.objects.get(organization=self.org)
        lines=list(order.lines.order_by("product_id"))
        self.assertEqual(order.supplier_id,self.supplier.pk)
        self.assertEqual(order.created_by_id,self.user.pk)
        self.assertFalse(order.system_prepared)
        self.assertEqual({line.product_id for line in lines},{self.product.pk,grouped.pk})
        for line in lines:
            self.assertIsNotNone(line.reorder_rule_id)
            self.assertEqual(line.quantity,line.suggested_quantity)
        self.assertEqual(next(line for line in lines if line.product_id==self.product.pk).suggested_position,Decimal("10.000"))
        self.assertEqual(StockMovement.objects.filter(organization=self.org).count(),movements_before)

        self.client.post(reverse("purchase_order_prepare_preferred_drafts"))
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.DRAFT).count(),1)
        refreshed=self.client.get(reverse("reorder_list"))
        self.assertEqual(sum(item["draft_exists"] for item in refreshed.context["recommendations"]),2)

    def test_system_command_prepares_unattributed_review_draft_once_across_tenants(self):
        from inventory.models import ReorderRule
        other_org=Organization.objects.create(name="No due stock")
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Scheduled vendor")
        ProductSupplierPreference.objects.create(product=self.product,supplier=supplier)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        before=StockMovement.objects.filter(organization=self.org).count()

        output=io.StringIO()
        call_command("prepare_preferred_reorder_drafts",stdout=output)
        order=PurchaseOrder.objects.get(organization=self.org)
        self.assertEqual(order.status,PurchaseOrder.Status.DRAFT)
        self.assertTrue(order.system_prepared)
        self.assertIsNone(order.created_by_id)
        self.assertEqual(order.lines.count(),1)
        self.assertFalse(PurchaseOrder.objects.filter(organization=other_org).exists())
        self.assertEqual(StockMovement.objects.filter(organization=self.org).count(),before)
        self.assertIn("No supplier was contacted",output.getvalue())

        call_command("prepare_preferred_reorder_drafts",stdout=io.StringIO())
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.DRAFT).count(),1)

    def test_database_rejects_system_prepared_purchase_order_attributed_to_human(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PurchaseOrder.objects.create(organization=self.org,supplier=self.supplier,
                    location=self.location,created_by=self.user,system_prepared=True)
        self.assertFalse(PurchaseOrder.objects.filter(organization=self.org).exists())

    def test_system_command_skips_missing_and_archived_preferred_suppliers(self):
        from inventory.models import ReorderRule
        valid_archived=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Archived vendor")
        ProductSupplierPreference.objects.create(product=self.product,supplier=valid_archived)
        ProductSupplierPreference.objects.filter(product=self.product).update(supplier=valid_archived)
        valid_archived.is_archived=True
        valid_archived.save(update_fields=("is_archived",))
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        no_preference=create_product(organization=self.org,actor=self.user,category=self.product.category,name="No vendor part")
        ReorderRule.objects.create(organization=self.org,product=no_preference,location=self.location,reorder_point=1,target_level=2)
        output=io.StringIO()
        call_command("prepare_preferred_reorder_drafts",stdout=output)
        self.assertFalse(PurchaseOrder.objects.exists())
        self.assertIn("without an active preferred supplier",output.getvalue())
        self.assertIn("skipped 0 rule(s) already in drafts and 2 rule(s)",output.getvalue())

    def test_preferred_replenishment_automation_splits_supplier_groups_at_five_lines(self):
        from inventory.models import ReorderRule
        self.client.force_login(self.user)
        for index in range(6):
            product=create_product(organization=self.org,actor=self.user,category=self.product.category,name=f"Auto part {index}")
            ProductSupplierPreference.objects.create(product=product,supplier=self.supplier)
            ReorderRule.objects.create(organization=self.org,product=product,location=self.location,reorder_point=0,target_level=2)
        response=self.client.post(reverse("purchase_order_prepare_preferred_drafts"))
        self.assertRedirects(response,reverse("reorder_list"))
        orders=list(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.DRAFT).order_by("pk"))
        self.assertEqual(len(orders),2)
        self.assertEqual(sorted(order.lines.count() for order in orders),[1,5])
        self.assertTrue(all(order.supplier_id==self.supplier.pk for order in orders))

    def test_preferred_supplier_rejects_cross_tenant_or_customer_party(self):
        foreign=Organization.objects.create(name="Other supplier tenant")
        foreign_supplier=Party.objects.create(organization=foreign,kind=Party.Kind.SUPPLIER,name="Private vendor")
        customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Not a vendor")
        for party in (foreign_supplier,customer):
            with self.assertRaises(ValidationError):
                ProductSupplierPreference(product=self.product,supplier=party).full_clean()

    def test_preferred_supplier_model_save_rejects_invalid_create_and_update(self):
        foreign=Organization.objects.create(name="Other preferred supplier tenant")
        invalid_suppliers=[
            Party.objects.create(organization=foreign,kind=Party.Kind.SUPPLIER,name="Foreign preferred vendor"),
            Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Customer instead of supplier"),
            Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Archived preferred vendor",is_archived=True),
        ]
        for supplier in invalid_suppliers:
            with self.subTest(supplier=supplier.name),self.assertRaises(ValidationError):
                ProductSupplierPreference(product=self.product,supplier=supplier).save()
        preference=ProductSupplierPreference.objects.create(product=self.product,supplier=self.supplier)
        for supplier in invalid_suppliers:
            with self.subTest(update_supplier=supplier.name),self.assertRaises(ValidationError):
                preference.supplier=supplier
                preference.save()
        preference.refresh_from_db()
        self.assertEqual(preference.supplier_id,self.supplier.pk)

    def test_assisted_purchase_creation_rejects_stale_signed_suggestion(self):
        from inventory.models import ReorderRule
        self.client.force_login(self.user)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        suggestion=self.client.get(reverse("reorder_list")).context["recommendations"][0]
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("1"))],reason="Receipt",idempotency_key=uuid.uuid4())
        response=self.client.post(reverse("purchase_order_create"),{
            "supplier":self.supplier.pk,"location":self.location.pk,"product":self.product.pk,"expected_unit":"each",
            "quantity":str(suggestion["suggested_quantity"]),"suggestion_token":suggestion["suggestion_token"],
        })
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"Stock changed after this suggestion was shown")
        self.assertFalse(PurchaseOrder.objects.exists())

    def test_assisted_approval_rejects_changes_after_draft_or_other_po_approval(self):
        from inventory.models import ReorderRule
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        self.client.force_login(self.user)
        suggestion=self.client.get(reverse("reorder_list")).context["recommendations"][0]
        assisted=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,suggestion["suggested_quantity"])],suggestion_token=suggestion["suggestion_token"])
        manual=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"2")])
        approve_purchase_order(organization=self.org,actor=self.user,order=manual)
        with self.assertRaisesMessage(CommerceError,"Replenishment changed"):
            approve_purchase_order(organization=self.org,actor=self.user,order=assisted)
        assisted.refresh_from_db(); self.assertEqual(assisted.status,PurchaseOrder.Status.DRAFT)

    def test_assisted_approval_rejects_draft_quantity_changed_after_creation(self):
        from inventory.models import ReorderRule
        self.client.force_login(self.user)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=11,target_level=15)
        suggestion=self.client.get(reverse("reorder_list"))
        item=suggestion.context["recommendations"][0]
        assisted=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,item["suggested_quantity"])],suggestion_token=item["suggestion_token"])
        line=assisted.lines.get(); line.quantity+=Decimal("1"); line.save(update_fields=("quantity",))
        with self.assertRaisesMessage(CommerceError,"Replenishment changed"):
            approve_purchase_order(organization=self.org,actor=self.user,order=assisted)
        assisted.refresh_from_db(); self.assertEqual(assisted.status,PurchaseOrder.Status.DRAFT)

    def test_supplier_choices_and_party_routes_are_tenant_scoped(self):
        other=Organization.objects.create(name="Other tenant")
        foreign=Party.objects.create(organization=other,kind=Party.Kind.SUPPLIER,name="Foreign supplier")
        self.client.force_login(self.user)
        page=self.client.get("/commerce/purchases/new/")
        self.assertNotContains(page,"Foreign supplier")
        response=self.client.get(f"/commerce/suppliers/{foreign.pk}/edit/")
        self.assertEqual(response.status_code,404)

    def test_quote_to_dispatch_browser_journey(self):
        self.client.force_login(self.user)
        response=self.client.post("/commerce/quotes/new/",{"customer":self.customer.pk,"product":self.product.pk,"expected_unit":"each","quantity":"2","unit_price":"3.25"})
        self.assertEqual(response.status_code,302)
        quote=Quote.objects.get(customer=self.customer)
        self.assertEqual(StockReservation.objects.count(),0)
        self.client.post(f"/commerce/quotes/{quote.pk}/accept/")
        response=self.client.post(f"/commerce/quotes/{quote.pk}/convert/",{"location":self.location.pk})
        self.assertEqual(response.status_code,302)
        order=SalesOrder.objects.get(source_quote=quote)
        line=order.lines.get(); key=uuid.uuid4()
        response=self.client.post(f"/commerce/orders/{order.pk}/lines/{line.pk}/dispatch/",{"quantity":"1","idempotency_key":key})
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("9.000"))

    def test_purchase_order_browser_journey(self):
        self.client.force_login(self.user)
        response=self.client.post("/commerce/purchases/new/",{"supplier":self.supplier.pk,"location":self.location.pk,"product":self.product.pk,"expected_unit":"each","quantity":"3"})
        self.assertEqual(response.status_code,302)
        po=PurchaseOrder.objects.get(supplier=self.supplier)
        line=po.lines.get()
        self.client.post(f"/commerce/purchases/{po.pk}/approve/")
        response=self.client.post(f"/commerce/purchases/{po.pk}/lines/{line.pk}/receive/",{"quantity":"2","idempotency_key":uuid.uuid4()})
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("12.000"))

    def test_sales_order_list_shows_live_per_product_dispatch_progress_without_writes(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Dispatch progress item",existing_code="PROGRESS-2")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",
            changes=[(self.location,Decimal("5"))],reason="Opening",idempotency_key=uuid.uuid4())
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(self.product.pk,"3","2.00"),(second.pk,"2","1.00")])
        first_line=order.lines.get(product=self.product)
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={first_line.pk:"1.5"})
        before={balance.product_id:balance.on_hand for balance in StockBalance.objects.filter(organization=self.org,location=self.location)}
        self.client.force_login(self.user)
        response=self.client.get(reverse("order_list"))
        self.assertEqual(response.status_code,200)
        order_in_list=response.context["orders"][0]
        states={item["line"].product_id:item for item in order_in_list.dispatch_progress}
        self.assertEqual(states[self.product.pk]["fulfilled"],Decimal("1.500"))
        self.assertEqual(states[self.product.pk]["status"],"Partially dispatched")
        self.assertEqual(states[second.pk]["status"],"Awaiting dispatch")
        self.assertContains(response,"1.500 / 3.000 each · Partially dispatched")
        self.assertEqual({balance.product_id:balance.on_hand for balance in StockBalance.objects.filter(organization=self.org,location=self.location)},before)

        cancel_order(organization=self.org,actor=self.user,order=order)
        response=self.client.get(reverse("order_list"))
        states={item["line"].product_id:item for item in response.context["orders"][0].dispatch_progress}
        self.assertEqual(states[self.product.pk]["status"],"Partially dispatched; remainder released")
        self.assertEqual(states[second.pk]["status"],"Cancelled before dispatch")
        legacy=SalesOrder.objects.create(organization=self.org,customer=self.customer,location=self.location,created_by=self.user)
        SalesOrderLine.objects.create(order=legacy,product=self.product,quantity=Decimal("2"),unit_price=Decimal("1.00"))
        response=self.client.get(reverse("order_list"))
        legacy_display=next(item for item in response.context["orders"] if item.pk==legacy.pk)
        self.assertEqual(legacy_display.dispatch_progress[0]["status"],"Not reserved")

    def test_repeat_purchase_order_prefills_open_balance_and_creates_fresh_draft_only(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Repeat purchase item",existing_code="PUR-REPEAT")
        before=StockBalance.objects.get(product=self.product,location=self.location).on_hand
        source=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(self.product.pk,"8"),(second.pk,"4")])
        approve_purchase_order(organization=self.org,actor=self.user,order=source)
        source_line=source.lines.get(product=self.product)
        receive_purchase_order(organization=self.org,actor=self.user,order=source,idempotency_key=uuid.uuid4(),quantities={source_line.pk:"3"})
        self.client.force_login(self.user)
        url=reverse("purchase_order_create")
        response=self.client.get(url,{"copy_from":source.pk})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"outstanding balance")
        initial=response.context["form"].initial
        self.assertEqual(initial["supplier"],self.supplier.pk)
        self.assertEqual(initial["location"],self.location.pk)
        self.assertEqual(initial["product"],self.product.pk)
        self.assertEqual(initial["quantity"],"5.000")
        self.assertEqual(initial["quantity_2"],"4.000")
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org).count(),1)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,before+Decimal("3"))

        response=self.client.post(url,{"copy_from":str(source.pk),"supplier":str(self.supplier.pk),"location":str(self.location.pk),
            "product":str(self.product.pk),"expected_unit":"each","quantity":"2","product_2":str(second.pk),"expected_unit_2":"each","quantity_2":"4"})
        self.assertEqual(response.status_code,302)
        repeat=PurchaseOrder.objects.filter(organization=self.org).exclude(pk=source.pk).get()
        self.assertEqual(repeat.status,PurchaseOrder.Status.DRAFT)
        self.assertEqual(repeat.lines.get(product=self.product).quantity,Decimal("2.000"))
        self.assertEqual(repeat.lines.get(product=second).quantity,Decimal("4.000"))
        source.refresh_from_db()
        source_line.refresh_from_db()
        self.assertEqual(source.status,PurchaseOrder.Status.APPROVED)
        self.assertEqual(source_line.quantity_received,Decimal("3.000"))
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,before+Decimal("3"))

    def test_repeat_purchase_order_refuses_mixed_fully_and_partially_received_lines(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Mixed receipt item",existing_code="PUR-MIXED")
        source=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(self.product.pk,"5"),(second.pk,"3")])
        approve_purchase_order(organization=self.org,actor=self.user,order=source)
        lines={line.product_id:line for line in source.lines.all()}
        receive_purchase_order(organization=self.org,actor=self.user,order=source,idempotency_key=uuid.uuid4(),quantities={
            lines[self.product.pk].pk:"5",lines[second.pk].pk:"1"})
        self.client.force_login(self.user)
        response=self.client.get(reverse("purchase_order_create"),{"copy_from":source.pk})
        self.assertContains(response,"already fully received line")
        self.assertFalse(response.context["form"].initial)

    def test_repeat_purchase_order_is_tenant_scoped_and_never_truncates_unavailable_source(self):
        source=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"2")])
        self.client.force_login(self.user)
        url=reverse("purchase_order_create")
        foreign=Organization.objects.create(name="Foreign purchase repeat workspace")
        other_user=User.objects.create_user(username="foreign-purchase-repeat",password="test-pass-12345")
        Membership.objects.create(user=other_user,organization=foreign,role=Membership.Role.OWNER)
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(url,{"copy_from":source.pk}).status_code,404)
        self.assertEqual(self.client.post(url,{"copy_from":source.pk}).status_code,404)
        self.client.force_login(self.user)
        Party.objects.filter(pk=self.supplier.pk).update(is_archived=True)
        response=self.client.get(url,{"copy_from":source.pk})
        self.assertContains(response,"No lines were silently omitted")
        self.assertFalse(response.context["form"].initial)
        StockLocation.objects.filter(pk=self.location.pk).update(is_active=True)
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Archived repeat item",existing_code="PUR-ARCHIVED")
        archived_source=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(second.pk,"2")])
        Product.objects.filter(pk=second.pk).update(is_archived=True)
        response=self.client.get(url,{"copy_from":archived_source.pk})
        self.assertContains(response,"No lines were silently omitted")
        self.assertFalse(response.context["form"].initial)
        Party.objects.filter(pk=self.supplier.pk).update(is_archived=False)
        StockLocation.objects.filter(pk=self.location.pk).update(is_active=False)
        response=self.client.get(url,{"copy_from":source.pk})
        self.assertContains(response,"No lines were silently omitted")
        self.assertFalse(response.context["form"].initial)

    def test_repeat_purchase_order_refuses_more_than_five_lines_without_truncating(self):
        products=[self.product]
        for index in range(5):
            products.append(create_product(organization=self.org,actor=self.user,category=self.product.category,
                name=f"Repeat PO limit {index}",existing_code=f"PO-LIMIT-{index}"))
        source=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(product.pk,"2") for product in products])
        self.client.force_login(self.user)
        response=self.client.get(reverse("purchase_order_create"),{"copy_from":source.pk})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"more than five lines")
        self.assertFalse(response.context["form"].initial)
        self.assertEqual(source.lines.count(),6)

    def test_bulk_dispatch_form_rejects_overage_then_posts_selected_lines(self):
        from .models import DispatchRequest
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second filter")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",changes=[(self.location,Decimal("5"))],reason="Opening",idempotency_key=uuid.uuid4())
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"4","2.50"),(second.pk,"3","1.00")])
        lines={line.product_id:line for line in order.lines.all()}
        self.client.force_login(self.user)
        url=reverse("order_dispatch_bulk",args=(order.pk,))
        response=self.client.post(url,{"idempotency_key":str(uuid.uuid4()),f"quantity_{lines[self.product.pk].pk}":"2",f"quantity_{lines[second.pk].pk}":"4"})
        self.assertEqual(response.status_code,200)
        self.assertIn("remaining amount",str(response.context["form"].errors))
        self.assertEqual(StockReservation.objects.get(sales_order=order,product=self.product).quantity_fulfilled,Decimal("0.000"))
        response=self.client.post(url,{"idempotency_key":str(uuid.uuid4()),f"quantity_{lines[self.product.pk].pk}":"2",f"quantity_{lines[second.pk].pk}":"1"})
        self.assertEqual(response.status_code,302)
        dispatch=DispatchRequest.objects.get(organization=self.org,sales_order=order)
        self.assertRedirects(response,reverse("order_delivery_note",args=(order.pk,dispatch.pk)))
        self.assertEqual(dispatch.lines.count(),2)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("8.000"))
        self.assertEqual(StockBalance.objects.get(product=second,location=self.location).on_hand,Decimal("4.000"))

    def test_bulk_dispatch_scan_lookup_focuses_primary_and_alternate_code_without_dispatching(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Scan dispatch second")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",
            changes=[(self.location,Decimal("5"))],reason="Opening",idempotency_key=uuid.uuid4())
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(self.product.pk,"3","1.00"),(second.pk,"2","1.00")])
        ProductCode.objects.create(organization=self.org,product=self.product,code="SALE-ALT",source="alternate")
        self.client.force_login(self.user)
        url=reverse("order_dispatch_bulk",args=(order.pk,))
        line=order.lines.get(product=self.product)
        for code in (self.product.primary_code,"SALE-ALT"):
            response=self.client.post(url,{"action":"scan_lookup","scan_code":code})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.context["focus_field_name"],f"quantity_{line.pk}")
            self.assertContains(response,"does not dispatch stock")
            self.assertContains(response,"autofocus")
            self.assertEqual(StockReservation.objects.get(sales_order=order,product=self.product).quantity_fulfilled,Decimal("0.000"))
            self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))

    def test_bulk_dispatch_scan_lookup_rejects_unknown_foreign_unlisted_and_fully_dispatched_codes(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Already dispatched filter")
        unlisted=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Unlisted dispatch filter",existing_code="UNLISTED-SALE")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=second.pk,kind="receive",
            changes=[(self.location,Decimal("5"))],reason="Opening",idempotency_key=uuid.uuid4())
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(self.product.pk,"3","1.00"),(second.pk,"2","1.00")])
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),
            quantities={order.lines.get(product=second).pk:"2"})
        foreign=Organization.objects.create(name="Foreign dispatch code")
        foreign_user=User.objects.create_user(username="foreign-dispatch-code",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Private dispatch filter",existing_code="FOREIGN-SALE")
        self.client.force_login(self.user)
        url=reverse("order_dispatch_bulk",args=(order.pk,))
        expected={
            "UNKNOWN-SALE":"No active product has that code",
            "X"*65:"Product codes must be 64 characters or fewer.",
            foreign_product.primary_code:"No active product has that code",
            unlisted.primary_code:"not listed on this sales order",
            second.primary_code:"already fully dispatched",
        }
        for code,message in expected.items():
            response=self.client.post(url,{"action":"scan_lookup","scan_code":code})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.context["focus_field_name"],"")
            self.assertContains(response,message)
        self.assertEqual(StockReservation.objects.get(sales_order=order,product=self.product).quantity_fulfilled,Decimal("0.000"))
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))

    def test_bulk_receipt_form_rejects_overage_then_receives_multiple_lines(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Second filter")
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"3"),(second.pk,"2")])
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        lines={line.product_id:line for line in po.lines.all()}
        self.client.force_login(self.user)
        url=reverse("purchase_order_receive_bulk",args=(po.pk,))
        response=self.client.post(url,{"idempotency_key":str(uuid.uuid4()),f"quantity_{lines[self.product.pk].pk}":"2",f"quantity_{lines[second.pk].pk}":"3"})
        self.assertEqual(response.status_code,200)
        self.assertIn("remaining amount",str(response.context["form"].errors))
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))
        response=self.client.post(url,{"idempotency_key":str(uuid.uuid4()),f"quantity_{lines[self.product.pk].pk}":"2",f"quantity_{lines[second.pk].pk}":"1"})
        self.assertEqual(response.status_code,302)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("12.000"))
        self.assertEqual(StockBalance.objects.get(product=second,location=self.location).on_hand,Decimal("1.000"))

    def test_bulk_receipt_scan_lookup_focuses_primary_and_alternate_code_without_receiving(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Scan second filter")
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(self.product.pk,"3"),(second.pk,"2")])
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        ProductCode.objects.create(organization=self.org,product=self.product,code="SUPPLIER-ALT",source="alternate")
        self.client.force_login(self.user)
        url=reverse("purchase_order_receive_bulk",args=(po.pk,))
        for code in (self.product.primary_code,"SUPPLIER-ALT"):
            response=self.client.post(url,{"action":"scan_lookup","scan_code":code})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.context["focus_field_name"],f"quantity_{po.lines.get(product=self.product).pk}")
            self.assertContains(response,"Scanning finds the open purchase-order line")
            self.assertContains(response,"autofocus")
            self.assertEqual(PurchaseOrderLine.objects.get(order=po,product=self.product).quantity_received,Decimal("0.000"))
            self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))

    def test_bulk_receipt_scan_lookup_rejects_unknown_foreign_unlisted_and_fully_received_codes(self):
        second=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Already received filter")
        unlisted=create_product(organization=self.org,actor=self.user,category=self.product.category,name="Unlisted filter",existing_code="UNLISTED1")
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,
            lines=[(self.product.pk,"3"),(second.pk,"2")])
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=uuid.uuid4(),
            quantities={po.lines.get(product=second).pk:"2"})
        foreign=Organization.objects.create(name="Foreign receipt code")
        foreign_user=User.objects.create_user(username="foreign-receipt-code",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Other",code_prefix="OTH")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,name="Private filter",existing_code="FOREIGN1")
        self.client.force_login(self.user)
        url=reverse("purchase_order_receive_bulk",args=(po.pk,))
        expected={
            "UNKNOWN1":"No active product has that code",
            "X"*65:"Product codes must be 64 characters or fewer.",
            foreign_product.primary_code:"No active product has that code",
            unlisted.primary_code:"not listed on this purchase order",
            second.primary_code:"already fully received",
        }
        for code,message in expected.items():
            response=self.client.post(url,{"action":"scan_lookup","scan_code":code})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.context["focus_field_name"],"")
            self.assertContains(response,message)
        self.assertEqual(PurchaseOrderLine.objects.get(order=po,product=self.product).quantity_received,Decimal("0.000"))
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))

    def test_archived_product_stock_errors_return_to_bulk_forms_without_partial_changes(self):
        order=self.order(2)
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=self.supplier,location=self.location,lines=[(self.product.pk,"3")])
        approve_purchase_order(organization=self.org,actor=self.user,order=po)
        self.product.is_archived=True
        self.product.save(update_fields=("is_archived",))
        self.client.force_login(self.user)
        order_line=order.lines.get()
        response=self.client.post(reverse("order_dispatch_bulk",args=(order.pk,)),{
            "idempotency_key":str(uuid.uuid4()),f"quantity_{order_line.pk}":"1",
        })
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.context["form"].non_field_errors())
        po_line=po.lines.get()
        response=self.client.post(reverse("purchase_order_receive_bulk",args=(po.pk,)),{
            "idempotency_key":str(uuid.uuid4()),f"quantity_{po_line.pk}":"1",
        })
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.context["form"].non_field_errors())
        self.assertEqual(StockReservation.objects.get(sales_order=order,product=self.product).quantity_fulfilled,Decimal("0.000"))
        self.assertEqual(PurchaseOrderLine.objects.get(pk=po_line.pk).quantity_received,Decimal("0.000"))
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("10.000"))

    def test_staff_can_dispatch_and_receive_but_not_approve(self):
        staff=User.objects.create_user(username="warehouse@example.test",password="test-pass-12345")
        Membership.objects.create(organization=self.org,user=staff,role=Membership.Role.STAFF)
        order=self.order(2); line=order.lines.get()
        key=uuid.uuid4()
        dispatch_order(organization=self.org,actor=staff,order=order,idempotency_key=key,quantities={line.pk:"1"})
        supplier_po=PurchaseOrder.objects.create(organization=self.org,supplier=self.supplier,location=self.location,created_by=self.user)
        po_line=PurchaseOrderLine.objects.create(order=supplier_po,product=self.product,quantity=Decimal("2"))
        approve_purchase_order(organization=self.org,actor=self.user,order=supplier_po)
        receipt,_=receive_purchase_order(organization=self.org,actor=staff,order=supplier_po,idempotency_key=uuid.uuid4(),quantities={po_line.pk:"1"})
        self.assertEqual(receipt.received_by_id,staff.pk)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(f"/commerce/orders/{order.pk}/lines/{line.pk}/dispatch/").status_code,200)
        self.assertEqual(self.client.get(f"/commerce/purchases/{supplier_po.pk}/lines/{po_line.pk}/receive/").status_code,200)
        with self.assertRaises(CommerceError): approve_purchase_order(organization=self.org,actor=staff,order=PurchaseOrder.objects.create(organization=self.org,supplier=self.supplier,location=self.location,created_by=self.user))

class SalesInvoiceWorkflowTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="invoice-owner",password="test-pass-12345")
        self.org=Organization.objects.create(name="Invoice Tenant")
        Membership.objects.create(user=self.user,organization=self.org,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=self.org,name="Parts",code_prefix="INV")
        self.product=create_product(organization=self.org,actor=self.user,category=category,name="Filter")
        self.location=StockLocation.objects.create(organization=self.org,name="Main",code="MAIN")
        self.customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Customer",email="buyer@example.test")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("10"))],reason="Opening",idempotency_key=uuid.uuid4())
        self.order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"5","10.00")])
        self.line=self.order.lines.get()

    def dispatch(self,quantity):
        dispatch_order(organization=self.org,actor=self.user,order=self.order,idempotency_key=uuid.uuid4(),quantities={self.line.pk:str(quantity)})

    def configure_currency(self,currency="USD"):
        config,_=SalesInvoiceSettings.objects.get_or_create(organization=self.org)
        config.currency_code=currency
        config.save(update_fields=["currency_code"])

    def test_invoice_draft_uses_only_dispatched_quantity_and_snapshots_tax_and_price(self):
        self.dispatch("2")
        self.configure_currency()
        config,_=SalesInvoiceSettings.objects.get_or_create(organization=self.org)
        config.tax_rate=Decimal("15.00"); config.tax_mode="exclusive"; config.save(update_fields=["tax_rate","tax_mode"])
        invoice=create_invoice_draft(organization=self.org,actor=self.user,order_id=self.order.pk,currency_confirmed=True)
        line=invoice.lines.get()
        self.assertEqual(line.quantity,Decimal("2")); self.assertEqual(line.subtotal_amount,Decimal("20.00"))
        self.assertEqual(line.tax_amount,Decimal("3.00")); self.assertEqual(invoice.total_amount,Decimal("23.00"))
        with self.assertRaisesMessage(CommerceError,"no dispatched quantities"):
            create_invoice_draft(organization=self.org,actor=self.user,order_id=self.order.pk)
        self.customer.name="Renamed customer"; self.customer.save(update_fields=["name"])
        Product.objects.filter(pk=self.product.pk).update(name="Renamed product")
        issued=issue_sales_invoice(organization=self.org,actor=self.user,invoice_id=invoice.pk)
        self.assertEqual(issued.invoice_number,"INV-000001")
        self.assertEqual(issued.customer_name_snapshot,"Customer")
        self.assertEqual(issued.lines.get().description_snapshot,"Filter")
        with self.assertRaises(ValidationError): issued.save()
        with self.assertRaises(ValidationError): issued.lines.get().save()
        with self.assertRaises(ValidationError): SalesInvoice.objects.filter(pk=issued.pk).update(total_amount=Decimal("0.00"))
        with self.assertRaises(ValidationError): SalesInvoice.objects.filter(pk=issued.pk).delete()
        with self.assertRaises(ValidationError): SalesInvoice.objects.bulk_create([issued])
        with self.assertRaises(ValidationError): issued.lines.filter(pk=issued.lines.get().pk).update(quantity=Decimal("1"))
        with self.assertRaises(ValidationError): issued.lines.filter(pk=issued.lines.get().pk).delete()
        with self.assertRaises(ValidationError): SalesInvoiceLine.objects.bulk_create([
            SalesInvoiceLine(invoice=issued,sales_order_line=self.line,product_code_snapshot="X",
                description_snapshot="X",unit_snapshot="each",quantity=Decimal("1"),unit_price=Decimal("1"),
                subtotal_amount=Decimal("1"),tax_amount=Decimal("0"),total_amount=Decimal("1"))
        ])

    def test_invoice_requires_explicit_currency_configuration_and_confirmation(self):
        self.dispatch("1")
        with self.assertRaisesMessage(CommerceError,"Set an organization currency"):
            create_invoice_draft(organization=self.org,actor=self.user,order_id=self.order.pk,currency_confirmed=True)
        self.configure_currency("CAD")
        with self.assertRaisesMessage(CommerceError,"Confirm that the configured currency"):
            create_invoice_draft(organization=self.org,actor=self.user,order_id=self.order.pk)

    def test_cancelled_draft_releases_dispatched_quantity_and_payment_is_idempotent(self):
        self.dispatch("2")
        self.configure_currency()
        draft=create_invoice_draft(organization=self.org,actor=self.user,order_id=self.order.pk,currency_confirmed=True)
        cancel_sales_invoice_draft(organization=self.org,actor=self.user,invoice_id=draft.pk)
        next_draft=create_invoice_draft(organization=self.org,actor=self.user,order_id=self.order.pk,currency_confirmed=True)
        issued=issue_sales_invoice(organization=self.org,actor=self.user,invoice_id=next_draft.pk)
        key=uuid.uuid4()
        first,created=record_invoice_payment(organization=self.org,actor=self.user,invoice_id=issued.pk,amount="10.00",reference="cash",idempotency_key=key)
        repeated,created_again=record_invoice_payment(organization=self.org,actor=self.user,invoice_id=issued.pk,amount="10.00",reference="cash",idempotency_key=key)
        self.assertTrue(created); self.assertFalse(created_again); self.assertEqual(first.pk,repeated.pk)
        with self.assertRaisesMessage(CommerceError,"different request"):
            record_invoice_payment(organization=self.org,actor=self.user,invoice_id=issued.pk,amount="9.00",reference="cash",idempotency_key=key)
        with self.assertRaisesMessage(CommerceError,"exceeds"):
            record_invoice_payment(organization=self.org,actor=self.user,invoice_id=issued.pk,amount="14.00",reference="cash")
        with self.assertRaises(ValidationError): first.delete()
        with self.assertRaises(ValidationError): InvoicePaymentRecord.objects.filter(pk=first.pk).delete()
        with self.assertRaises(ValidationError): InvoicePaymentRecord.objects.filter(pk=first.pk).update(reference="changed")
        self.assertEqual(InvoicePaymentRecord.objects.filter(invoice=issued).count(),1)

    def test_end_to_end_invoice_views_issue_and_record_manual_payment(self):
        self.client=Client()
        self.client.force_login(self.user)
        self.dispatch("2")
        self.configure_currency("GBP")
        response=self.client.post(reverse("invoice_create_from_order",args=[self.order.pk]),{"confirm_currency":"on"})
        self.assertEqual(response.status_code,302)
        invoice=SalesInvoice.objects.get(organization=self.org)
        self.assertEqual(response.url,reverse("sales_invoice_detail",args=[invoice.pk]))
        response=self.client.post(reverse("sales_invoice_issue",args=[invoice.pk]))
        self.assertEqual(response.status_code,302)
        invoice.refresh_from_db(); self.assertEqual(invoice.invoice_number,"INV-000001")
        response=self.client.post(reverse("sales_invoice_detail",args=[invoice.pk]),{
            "amount":"5.00","reference":"cash","idempotency_key":str(uuid.uuid4())})
        self.assertEqual(response.status_code,302)
        self.assertEqual(InvoicePaymentRecord.objects.filter(invoice=invoice,amount=Decimal("5.00")).count(),1)
        self.assertEqual(self.client.get(reverse("sales_invoice_list")).status_code,200)
        self.assertEqual(self.client.get(reverse("sales_invoice_settings")).status_code,200)


class SalesEnquiryWorkflowTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="enquiry-owner",password="test-pass-12345")
        self.org=Organization.objects.create(name="Enquiry workspace")
        self.membership=Membership.objects.create(user=self.user,organization=self.org,role=Membership.Role.OWNER)
        self.client.force_login(self.user)
        self.category=Category.objects.create(organization=self.org,name="Enquiry parts",code_prefix="ENQ")
        self.product=create_product(organization=self.org,actor=self.user,category=self.category,name="Filter",unit="each")
        self.customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Apex Repairs",email="apex@example.test")

    def create_enquiry(self, **changes):
        values={"customer":str(self.customer.pk),"contact_name":"", "contact_email":"", "contact_phone":"",
            "subject":"Need replacement filters", "details":"Please quote two filters for our warehouse.", "priority":"normal"}
        values.update(changes)
        return self.client.post(reverse("enquiry_create"),values)

    def test_enquiry_identifies_exact_product_code_checks_current_availability_and_prefills_reviewable_quote(self):
        code=self.product.primary_code
        location=StockLocation.objects.create(organization=self.org,name="Main",code="MAIN")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",
            changes=[(location,Decimal("5"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        response=self.create_enquiry(subject="Please quote",details=f"We need 8 x {code} for our site.")
        enquiry=SalesEnquiry.objects.latest("pk")

        detail=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,)))
        self.assertEqual(detail.status_code,200)
        match=detail.context["identified_products"][0]
        self.assertEqual(match["product"],self.product)
        self.assertEqual(match["requested_quantity"],Decimal("8"))
        self.assertTrue(match["shortage"])
        self.assertContains(detail,"Shortage against total available stock")
        self.assertEqual(StockReservation.objects.filter(organization=self.org).count(),0)

        quote_form=self.client.get(reverse("quote_create"),{"enquiry_id":enquiry.pk,"matched_product":self.product.pk})
        self.assertEqual(quote_form.status_code,200)
        self.assertEqual(quote_form.context["form"]["product"].value(),self.product.pk)
        self.assertEqual(quote_form.context["form"]["quantity"].value(),"8")
        self.assertEqual(quote_form.context["form"]["unit_price"].value(),None)

    def test_enquiry_matches_supplier_specific_cross_reference_without_fabricating_quantity(self):
        from .models import SupplierProductCode
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Supply source")
        SupplierProductCode.objects.create(organization=self.org,supplier=supplier,product=self.product,code="SUP-FLTR-77")
        response=self.create_enquiry(subject="Replacement part",details="Can you quote SUP-FLTR-77?")
        enquiry=SalesEnquiry.objects.latest("pk")
        detail=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,)))
        self.assertEqual(len(detail.context["identified_products"]),1)
        match=detail.context["identified_products"][0]
        self.assertEqual(match["product"],self.product)
        self.assertIsNone(match["requested_quantity"])
        self.assertIn(("SUP-FLTR-77","Supply source reference"),match["codes"])
        self.assertContains(detail,"Quantity needs confirmation")

    def test_enquiry_reports_stock_spread_across_locations_without_claiming_single_site_fulfilment(self):
        code=self.product.primary_code
        for name,location_code in (("North","NORTH"),("South","SOUTH")):
            location=StockLocation.objects.create(organization=self.org,name=name,code=location_code)
            apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",
                changes=[(location,Decimal("4"))],reason="Recorded opening",idempotency_key=uuid.uuid4())
        self.create_enquiry(subject="Request",details=f"Need 7 x {code}.")
        enquiry=SalesEnquiry.objects.latest("pk")
        detail=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,)))
        match=detail.context["identified_products"][0]
        self.assertFalse(match["shortage"])
        self.assertFalse(match["single_location_can_fulfill"])
        self.assertTrue(match["stock_spread_across_locations"])
        self.assertContains(detail,"Available across sites; transfer or split fulfilment may be needed")

    def test_enquiry_matching_is_tenant_scoped_and_conflicting_quantities_require_review(self):
        foreign=Organization.objects.create(name="Other enquiry workspace")
        foreign_user=User.objects.create_user(username="enquiry-code-foreign",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(organization=foreign,name="Other",code_prefix="OTH")
        private_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,
            name="Private item",existing_code="PRIVATE-ENQ-88")
        response=self.create_enquiry(subject="Parts",details="Need 1 x PRIVATE-ENQ-88; also 2 x PRIVATE-ENQ-88.")
        enquiry=SalesEnquiry.objects.latest("pk")
        detail=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,)))
        self.assertEqual(detail.context["identified_products"],[])
        self.assertNotContains(detail,private_product.name)

        response=self.create_enquiry(subject="Repeated request",details=f"Need 1 x {self.product.primary_code} and 2 x {self.product.primary_code}.")
        enquiry=SalesEnquiry.objects.latest("pk")
        match=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,))).context["identified_products"][0]
        self.assertTrue(match["quantity_ambiguous"])
        self.assertIsNone(match["requested_quantity"])

    def test_shared_supplier_reference_lists_all_candidates_instead_of_choosing_one(self):
        from .models import SupplierProductCode
        second=create_product(organization=self.org,actor=self.user,category=self.category,name="Alternate filter",existing_code="ALT-ENQ-55")
        first_supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Vendor one")
        second_supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Vendor two")
        SupplierProductCode.objects.create(organization=self.org,supplier=first_supplier,product=self.product,code="COMMON-ITEM-9")
        SupplierProductCode.objects.create(organization=self.org,supplier=second_supplier,product=second,code="COMMON-ITEM-9")
        self.create_enquiry(subject="Sourcing reference",details="Can you quote COMMON-ITEM-9?")
        enquiry=SalesEnquiry.objects.latest("pk")
        matches=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,))).context["identified_products"]
        self.assertEqual({match["product"].pk for match in matches},{self.product.pk,second.pk})
        self.assertTrue(all(match["requested_quantity"] is None for match in matches))

    def test_manager_can_record_search_update_and_triage_enquiry(self):
        response=self.create_enquiry()
        enquiry=SalesEnquiry.objects.get(organization=self.org)
        self.assertRedirects(response,reverse("enquiry_detail",args=(enquiry.pk,)))
        self.assertContains(self.client.get(reverse("enquiry_list")),"Need replacement filters")
        legacy=self.client.get(reverse("enquiry_list"),{"q":"private contact@example.test"})
        self.assertRedirects(legacy,reverse("enquiry_list"))
        response=self.client.post(reverse("enquiry_list"),{"q":"warehouse","status":"new"})
        self.assertContains(response,"Need replacement filters")
        self.assertEqual(response.request["PATH_INFO"],reverse("enquiry_list"))
        response=self.client.post(reverse("enquiry_manage",args=(enquiry.pk,)),{
            "customer":str(self.customer.pk),"priority":"high","status":"in_progress",
        })
        self.assertRedirects(response,reverse("enquiry_detail",args=(enquiry.pk,)))
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status,SalesEnquiry.Status.IN_PROGRESS)
        self.assertEqual(enquiry.priority,SalesEnquiry.Priority.HIGH)
        self.assertEqual(enquiry.updated_by,self.user)

    def test_unlinked_enquiry_requires_a_contact_name_and_customer_before_quote(self):
        response=self.create_enquiry(customer="",contact_name="")
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"Enter a contact name or choose an existing customer.")
        response=self.create_enquiry(customer="",contact_name="Walk-in buyer")
        enquiry=SalesEnquiry.objects.latest("pk")
        self.assertRedirects(response,reverse("enquiry_detail",args=(enquiry.pk,)))
        detail=self.client.get(reverse("enquiry_detail",args=(enquiry.pk,)))
        self.assertContains(detail,"Link this enquiry to an existing customer")

    def test_enquiry_converts_to_linked_quote_once_without_reserving_stock(self):
        response=self.create_enquiry(contact_name="Sam Buyer",contact_email="sam@apex.example.test",contact_phone="+27 82 555 0100")
        enquiry=SalesEnquiry.objects.latest("pk")
        get=self.client.get(reverse("quote_create"),{"enquiry_id":enquiry.pk})
        self.assertEqual(get.status_code,200)
        self.assertContains(get,"Quote for enquiry")
        self.assertEqual(get.context["form"]["customer"].value(),self.customer.pk)
        posted=self.client.post(reverse("quote_create"),{
            "enquiry_id":str(enquiry.pk),"customer":str(self.customer.pk),
            "product":str(self.product.pk),"quantity":"2","unit_price":"8.50","expected_unit":"each",
        })
        self.assertRedirects(posted,reverse("enquiry_detail",args=(enquiry.pk,)))
        quote=Quote.objects.get(organization=self.org,source_enquiry=enquiry)
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status,SalesEnquiry.Status.QUOTED)
        self.assertEqual(enquiry.source_quote,quote)
        self.assertEqual(quote.contact_name_snapshot,"Sam Buyer")
        self.assertEqual(quote.contact_email_snapshot,"sam@apex.example.test")
        self.assertEqual(quote.contact_phone_snapshot,"+27 82 555 0100")
        quote_document=self.client.get(reverse("quote_document",args=(quote.pk,)))
        self.assertContains(quote_document,"Attention: Sam Buyer")
        self.assertContains(quote_document,"sam@apex.example.test")
        self.assertContains(quote_document,"+27 82 555 0100")
        self.assertFalse(StockReservation.objects.filter(organization=self.org,product=self.product).exists())
        retry=self.client.get(reverse("quote_create"),{"enquiry_id":enquiry.pk})
        self.assertRedirects(retry,reverse("enquiry_detail",args=(enquiry.pk,)))
        self.assertEqual(Quote.objects.filter(source_enquiry=enquiry).count(),1)

    def test_quote_contact_snapshot_falls_back_per_field_to_customer_directory(self):
        enquiry=SalesEnquiry.objects.create(organization=self.org,customer=self.customer,
            contact_name="",contact_email="",contact_phone="",subject="Directory contact",
            details="Use our saved details",created_by=self.user)
        quote=create_quote(organization=self.org,actor=self.user,customer=self.customer,
            lines=[(self.product.pk,Decimal("1"),Decimal("2.00"))],
            expected_units={self.product.pk:self.product.unit},source_enquiry=enquiry)
        self.assertEqual(quote.contact_name_snapshot,self.customer.name)
        self.assertEqual(quote.contact_email_snapshot,self.customer.email)
        self.assertEqual(quote.contact_phone_snapshot,self.customer.phone)

    def test_quote_status_cannot_be_set_without_quote_and_cross_tenant_enquiry_is_hidden(self):
        self.create_enquiry()
        enquiry=SalesEnquiry.objects.latest("pk")
        invalid=self.client.post(reverse("enquiry_manage",args=(enquiry.pk,)),{
            "customer":str(self.customer.pk),"priority":"normal","status":"quoted",
        })
        self.assertEqual(invalid.status_code,400)
        self.assertContains(invalid,"Convert this enquiry to a quote before marking it quoted.",status_code=400)
        other=Organization.objects.create(name="Other enquiry workspace")
        foreign_user=User.objects.create_user(username="foreign-enquiry-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=other,role=Membership.Role.OWNER)
        foreign=SalesEnquiry.objects.create(organization=other,contact_name="Private contact",subject="Private request",
            details="Private details",created_by=foreign_user)
        response=self.client.get(reverse("enquiry_detail",args=(foreign.pk,)))
        self.assertEqual(response.status_code,404)

    def test_read_only_member_can_view_but_cannot_create_or_manage_enquiries(self):
        self.create_enquiry()
        enquiry=SalesEnquiry.objects.latest("pk")
        self.membership.role=Membership.Role.READ_ONLY
        self.membership.save(update_fields=("role",))
        self.assertEqual(self.client.get(reverse("enquiry_detail",args=(enquiry.pk,))).status_code,200)
        self.assertRedirects(self.client.get(reverse("enquiry_create")),reverse("dashboard"))
        self.assertRedirects(self.client.post(reverse("enquiry_manage",args=(enquiry.pk,)),{
            "customer":str(self.customer.pk),"priority":"normal","status":"closed",
        }),reverse("dashboard"))


@skipUnlessDBFeature("has_select_for_update")
class CommerceConcurrencyTests(TransactionTestCase):
    reset_sequences=True
    def setUp(self):
        self.user=User.objects.create_user(username="parallel",password="test-pass-12345")
        self.org=Organization.objects.create(name="Parallel")
        Membership.objects.create(user=self.user,organization=self.org,role=Membership.Role.OWNER)
        category=Category.objects.create(organization=self.org,name="Parts",code_prefix="PAR")
        self.product=create_product(organization=self.org,actor=self.user,category=category,name="Widget")
        self.location=StockLocation.objects.create(organization=self.org,name="Main",code="MAIN")
        self.customer=Party.objects.create(organization=self.org,kind=Party.Kind.CUSTOMER,name="Customer")
        apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,kind="receive",changes=[(self.location,Decimal("5"))],reason="Opening",idempotency_key=uuid.uuid4())
    def test_concurrent_preferred_replenishment_runs_create_only_one_draft(self):
        from inventory.models import ReorderRule
        from .services import prepare_preferred_reorder_drafts
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Automatic supplier")
        ProductSupplierPreference.objects.create(product=self.product,supplier=supplier)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=6,target_level=10)
        barrier=Barrier(2)
        def prepare(_):
            try:
                barrier.wait(timeout=10)
                orders,_=prepare_preferred_reorder_drafts(organization=self.org,actor=self.user)
                return len(orders)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(prepare,range(2)))
        self.assertEqual(sum(outcomes),1)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.DRAFT).count(),1)

    def test_concurrent_system_preparation_creates_one_unattributed_draft(self):
        from inventory.models import ReorderRule
        from .services import prepare_preferred_reorder_drafts
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="System prepared vendor")
        ProductSupplierPreference.objects.create(product=self.product,supplier=supplier)
        ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=6,target_level=10)
        barrier=Barrier(2)
        def prepare(_):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                orders,_=prepare_preferred_reorder_drafts(organization=self.org,actor=None,system_prepared=True)
                return len(orders)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(prepare,range(2)))
        self.assertEqual(sum(outcomes),1)
        order=PurchaseOrder.objects.get(organization=self.org)
        self.assertTrue(order.system_prepared)
        self.assertIsNone(order.created_by_id)

    def test_concurrent_quote_conversion_from_one_enquiry_creates_one_quote(self):
        enquiry=SalesEnquiry.objects.create(organization=self.org,customer=self.customer,contact_name="",
            subject="Race quote",details="One quotation",created_by=self.user)
        start=Barrier(2)

        def run():
            close_old_connections()
            try:
                start.wait(timeout=10)
                try:
                    create_quote(organization=self.org,actor=self.user,customer=self.customer,
                        lines=[(self.product.pk,Decimal("1"),Decimal("1.00"))],source_enquiry=enquiry)
                    return "created"
                except CommerceError:
                    return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(lambda _:run(),range(2)))
        self.assertEqual(sorted(outcomes),["conflict","created"])
        self.assertEqual(Quote.objects.filter(organization=self.org,source_enquiry=enquiry).count(),1)
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status,SalesEnquiry.Status.QUOTED)

    def test_concurrent_enquiry_close_and_quote_conversion_preserve_consistent_state(self):
        from .services import update_sales_enquiry
        enquiry=SalesEnquiry.objects.create(organization=self.org,customer=self.customer,subject="Race close",
            details="Close or quote",created_by=self.user)
        start=Barrier(2)

        def quote():
            close_old_connections()
            try:
                start.wait(timeout=10)
                try:
                    create_quote(organization=self.org,actor=self.user,customer=self.customer,
                        lines=[(self.product.pk,Decimal("1"),Decimal("1.00"))],source_enquiry=enquiry)
                    return "quote"
                except CommerceError:
                    return "conflict"
            finally:
                connections.close_all()

        def close_enquiry():
            close_old_connections()
            try:
                start.wait(timeout=10)
                try:
                    update_sales_enquiry(organization=self.org,actor=self.user,enquiry_id=enquiry.pk,
                        customer=self.customer,priority=SalesEnquiry.Priority.HIGH,status=SalesEnquiry.Status.CLOSED)
                    return "closed"
                except CommerceError:
                    return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=[pool.submit(quote),pool.submit(close_enquiry)]
            results=[future.result() for future in outcomes]
        enquiry.refresh_from_db()
        if "closed" in results:
            self.assertEqual(enquiry.status,SalesEnquiry.Status.CLOSED)
            self.assertFalse(Quote.objects.filter(source_enquiry=enquiry).exists())
        else:
            self.assertEqual(results.count("quote"),1)
            self.assertEqual(enquiry.status,SalesEnquiry.Status.QUOTED)
            self.assertTrue(Quote.objects.filter(source_enquiry=enquiry).exists())
    def test_concurrent_supplier_return_requests_cannot_exceed_received_quantity(self):
        from .services import create_supplier_return
        po=create_purchase_order(organization=self.org,actor=self.user,supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Return supplier"),location=self.location,lines=[(self.product.pk,"2")])
        po_line=po.lines.get(); approve_purchase_order(organization=self.org,actor=self.user,order=po)
        receive_purchase_order(organization=self.org,actor=self.user,order=po,idempotency_key=uuid.uuid4(),quantities={po_line.pk:"2"})
        barrier=Barrier(2)
        def request_return(index):
            try:
                barrier.wait(timeout=10)
                create_supplier_return(organization=self.org,actor=self.user,purchase_order_line_id=po_line.pk,quantity="2",reason=f"Duplicate return {index}",idempotency_key=uuid.uuid4())
                return True
            except CommerceError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(request_return,range(2)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(SupplierReturn.objects.filter(organization=self.org).count(),1)
    def test_concurrent_contact_imports_cannot_create_case_variant_duplicates(self):
        content=b"name,email,phone,status\nConcurrent supplier,,,active\n"
        batches=[create_party_import_preview(organization=self.org,actor=self.user,kind=Party.Kind.SUPPLIER,content=content,file_name=f"batch-{index}.csv") for index in range(2)]
        barrier=Barrier(2)
        def commit(batch):
            try:
                barrier.wait(timeout=10)
                commit_party_import(organization=self.org,actor=self.user,batch_id=batch.pk)
                return True
            except CommerceError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(commit,batches))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(Party.objects.filter(organization=self.org,kind=Party.Kind.SUPPLIER,name__iexact="Concurrent supplier").count(),1)
    def test_concurrent_supplier_code_additions_cannot_create_ambiguous_mapping(self):
        from django.core.exceptions import ValidationError
        from .sourcing import add_supplier_product_code
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Concurrent supplier code")
        barrier=Barrier(2)
        def add(_):
            try:
                barrier.wait(timeout=10)
                add_supplier_product_code(organization=self.org,actor=self.user,product_id=self.product.pk,
                    supplier_id=supplier.pk,code="SUPPLIER-SHARED")
                return True
            except (ValidationError,IntegrityError):
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(add,range(2)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(SupplierProductCode.objects.filter(organization=self.org,supplier=supplier,code="SUPPLIER-SHARED").count(),1)
    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_dispatch_key_reuse_for_different_orders_is_rejected_cleanly(self):
        from .models import DispatchLine, DispatchRequest
        first=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"1","1.00")])
        second=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"1","1.00")])
        key=uuid.uuid4()
        barrier=Barrier(2)
        def dispatch(order):
            try:
                barrier.wait(timeout=10)
                dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=key,quantities={order.lines.get().pk:"1"})
                return True
            except CommerceError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(dispatch,(first,second)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(DispatchRequest.objects.filter(organization=self.org,idempotency_key=key).count(),1)
        self.assertEqual(sum(DispatchLine.objects.filter(dispatch_request__organization=self.org,
            dispatch_request__idempotency_key=key).values_list("quantity",flat=True)),Decimal("1.000"))
    def test_concurrent_orders_cannot_reserve_more_than_stock(self):
        barrier=Barrier(2)
        def reserve(_):
            try:
                barrier.wait(timeout=10)
                create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"4","1.00")])
                return True
            except InsufficientStock: return False
            finally: connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool: outcomes=list(pool.map(reserve,range(2)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(sum(StockReservation.objects.values_list("quantity_reserved",flat=True)),Decimal("4.000"))

    def test_concurrent_return_requests_cannot_exceed_dispatched_quantity(self):
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"4","1.00")])
        line=order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"2"})
        barrier=Barrier(2)
        def request_return(_):
            try:
                barrier.wait(timeout=10)
                create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=line.pk,quantity="1.5",reason="Parallel return",idempotency_key=uuid.uuid4())
                return True
            except CommerceError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(request_return,range(2)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(SalesReturn.objects.filter(organization=self.org,status=SalesReturn.Status.PENDING).count(),1)

    def test_concurrent_return_approval_restocks_once(self):
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"4","1.00")])
        line=order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"2"})
        record,_=create_sales_return(organization=self.org,actor=self.user,order_id=order.pk,order_line_id=line.pk,quantity="2",reason="Parallel inspection",idempotency_key=uuid.uuid4())
        barrier=Barrier(2)
        def approve(_):
            try:
                barrier.wait(timeout=10)
                approve_sales_return(organization=self.org,actor=self.user,return_id=record.pk,restock_quantity="2")
                return True
            except CommerceError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(approve,range(2)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("5.000"))
        self.assertEqual(StockMovement.objects.filter(kind="receive",transaction__reason=f"Customer return #{record.pk} inspection").count(),1)

    def test_concurrent_assisted_creation_cannot_create_duplicate_drafts(self):
        from inventory.models import ReorderRule
        from inventory.services import reorder_recommendations
        rule=ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=6,target_level=10)
        recommendation=reorder_recommendations(self.org)[0]
        token=signing.dumps({
            "organization":self.org.pk,"rule":rule.pk,"product":self.product.pk,"location":self.location.pk,
            "quantity":format(recommendation["suggested_quantity"],"f"),"position":format(recommendation["inventory_position"],"f"),
        },salt="stocksystem.reorder-suggestion",compress=True)
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Concurrent vendor")
        barrier=Barrier(2)
        def create(_):
            try:
                barrier.wait(timeout=10)
                create_purchase_order(organization=self.org,actor=self.user,supplier=supplier,location=self.location,
                    lines=[(self.product.pk,recommendation["suggested_quantity"])],suggestion_token=token)
                return True
            except CommerceError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(create,range(2)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.DRAFT).count(),1)

    def test_assisted_purchase_approval_waits_for_stock_change_then_rejects_stale_suggestion(self):
        from inventory.models import ReorderRule
        from inventory.services import reorder_recommendations
        rule=ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=6,target_level=10)
        recommendation=reorder_recommendations(self.org)[0]
        token=signing.dumps({
            "organization":self.org.pk,"rule":rule.pk,"product":self.product.pk,"location":self.location.pk,
            "quantity":format(recommendation["suggested_quantity"],"f"),"position":format(recommendation["inventory_position"],"f"),
        },salt="stocksystem.reorder-suggestion",compress=True)
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Stock race vendor")
        order=create_purchase_order(organization=self.org,actor=self.user,supplier=supplier,location=self.location,
            lines=[(self.product.pk,recommendation["suggested_quantity"])],suggestion_token=token)
        stock_written=Event()
        allow_stock_commit=Event()
        approval_started=Event()
        approval_connection_ready=Event()
        approval_backend_pid=[]
        approval_setup_error=[]

        def receive_and_hold_commit():
            try:
                with transaction.atomic():
                    apply_stock_transaction(organization=self.org,actor=self.user,product_id=self.product.pk,
                        kind="receive",changes=[(self.location,Decimal("1"))],reason="Concurrent supplier delivery",idempotency_key=uuid.uuid4())
                    stock_written.set()
                    if not allow_stock_commit.wait(timeout=10):
                        raise TimeoutError("stock transaction was not released")
            finally:
                connections.close_all()

        def approve():
            approval_started.set()
            try:
                connection=connections["default"]
                connection.ensure_connection()
                approval_backend_pid.append(connection.connection.info.backend_pid)
                approval_connection_ready.set()
                approve_purchase_order(organization=self.org,actor=self.user,order=PurchaseOrder.objects.get(pk=order.pk))
                return True
            except CommerceError:
                return False
            except Exception as error:
                approval_setup_error.append(repr(error))
                approval_connection_ready.set()
                raise
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            stock_future=pool.submit(receive_and_hold_commit)
            self.assertTrue(stock_written.wait(timeout=10))
            approval_future=pool.submit(approve)
            self.assertTrue(approval_started.wait(timeout=10))
            self.assertTrue(approval_connection_ready.wait(timeout=10),str(approval_setup_error))
            self.assertTrue(approval_backend_pid,str(approval_setup_error))
            wait_deadline=monotonic()+10
            while monotonic()<wait_deadline:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s",[approval_backend_pid[0]])
                    row=cursor.fetchone()
                if row and row[0]=="Lock":
                    break
                sleep(0.01)
            self.assertTrue(row and row[0]=="Lock","purchase approval did not contend on the uncommitted stock balance")
            allow_stock_commit.set()
            stock_future.result(timeout=10)
            self.assertFalse(approval_future.result(timeout=10))
        order.refresh_from_db()
        self.assertEqual(order.status,PurchaseOrder.Status.DRAFT)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("6.000"))
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.APPROVED).count(),0)

    def test_assisted_purchase_approval_waits_for_customer_reservation_then_rejects_stale_suggestion(self):
        from inventory.models import ReorderRule
        from inventory.services import reorder_recommendations
        rule=ReorderRule.objects.create(organization=self.org,product=self.product,location=self.location,reorder_point=5,target_level=10)
        recommendation=reorder_recommendations(self.org)[0]
        token=signing.dumps({
            "organization":self.org.pk,"rule":rule.pk,"product":self.product.pk,"location":self.location.pk,
            "quantity":format(recommendation["suggested_quantity"],"f"),"position":format(recommendation["inventory_position"],"f"),
        },salt="stocksystem.reorder-suggestion",compress=True)
        supplier=Party.objects.create(organization=self.org,kind=Party.Kind.SUPPLIER,name="Reservation race vendor")
        order=create_purchase_order(organization=self.org,actor=self.user,supplier=supplier,location=self.location,
            lines=[(self.product.pk,recommendation["suggested_quantity"])],suggestion_token=token)
        reservation_written=Event()
        allow_reservation_commit=Event()
        approval_started=Event()
        approval_connection_ready=Event()
        approval_backend_pid=[]
        approval_setup_error=[]

        def reserve_and_hold_commit():
            try:
                with transaction.atomic():
                    create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
                        lines=[(self.product.pk,"1","1.00")])
                    reservation_written.set()
                    if not allow_reservation_commit.wait(timeout=10):
                        raise TimeoutError("reservation transaction was not released")
            finally:
                connections.close_all()

        def approve():
            approval_started.set()
            try:
                connection=connections["default"]
                connection.ensure_connection()
                approval_backend_pid.append(connection.connection.info.backend_pid)
                approval_connection_ready.set()
                approve_purchase_order(organization=self.org,actor=self.user,order=PurchaseOrder.objects.get(pk=order.pk))
                return True
            except CommerceError:
                return False
            except Exception as error:
                approval_setup_error.append(repr(error))
                approval_connection_ready.set()
                raise
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            reservation_future=pool.submit(reserve_and_hold_commit)
            self.assertTrue(reservation_written.wait(timeout=10))
            approval_future=pool.submit(approve)
            self.assertTrue(approval_started.wait(timeout=10))
            self.assertTrue(approval_connection_ready.wait(timeout=10),str(approval_setup_error))
            self.assertTrue(approval_backend_pid,str(approval_setup_error))
            wait_deadline=monotonic()+10
            while monotonic()<wait_deadline:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s",[approval_backend_pid[0]])
                    row=cursor.fetchone()
                if row and row[0]=="Lock":
                    break
                sleep(0.01)
            self.assertTrue(row and row[0]=="Lock","purchase approval did not contend on the uncommitted stock reservation balance")
            allow_reservation_commit.set()
            reservation_future.result(timeout=10)
            self.assertFalse(approval_future.result(timeout=10))
        order.refresh_from_db()
        self.assertEqual(order.status,PurchaseOrder.Status.DRAFT)
        self.assertEqual(StockBalance.objects.get(product=self.product,location=self.location).on_hand,Decimal("5.000"))
        self.assertEqual(StockReservation.objects.get(product=self.product,location=self.location).open_quantity,Decimal("1.000"))
        self.assertEqual(PurchaseOrder.objects.filter(organization=self.org,status=PurchaseOrder.Status.APPROVED).count(),0)

    def test_concurrent_invoice_issue_allocates_distinct_sequential_numbers(self):
        from .services import create_invoice_draft, issue_sales_invoice
        config,_=SalesInvoiceSettings.objects.get_or_create(organization=self.org)
        config.currency_code="USD"; config.save(update_fields=["currency_code"])
        invoices=[]
        for _ in range(2):
            order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,lines=[(self.product.pk,"1","5.00")])
            line=order.lines.get()
            dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:"1"})
            invoices.append(create_invoice_draft(organization=self.org,actor=self.user,order_id=order.pk,currency_confirmed=True))
        barrier=Barrier(2)
        def issue(invoice_id):
            try:
                barrier.wait(timeout=10)
                result=issue_sales_invoice(organization=self.org,actor=self.user,invoice_id=invoice_id)
                return result.invoice_number
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            numbers=list(pool.map(issue,[invoice.pk for invoice in invoices]))
        self.assertEqual(set(numbers),{"INV-000001","INV-000002"})

    def _issued_invoice_for_payment_race(self, *, quantity="4", unit_price="10.00"):
        from .services import create_invoice_draft, issue_sales_invoice
        config,_=SalesInvoiceSettings.objects.get_or_create(organization=self.org)
        config.currency_code="USD"
        config.save(update_fields=("currency_code",))
        order=create_order(organization=self.org,actor=self.user,customer=self.customer,location=self.location,
            lines=[(self.product.pk,quantity,unit_price)])
        line=order.lines.get()
        dispatch_order(organization=self.org,actor=self.user,order=order,idempotency_key=uuid.uuid4(),quantities={line.pk:quantity})
        draft=create_invoice_draft(organization=self.org,actor=self.user,order_id=order.pk,currency_confirmed=True)
        return issue_sales_invoice(organization=self.org,actor=self.user,invoice_id=draft.pk)

    def test_concurrent_competing_payments_cannot_overpay_invoice(self):
        invoice=self._issued_invoice_for_payment_race()
        barrier=Barrier(2)

        def pay(reference):
            try:
                barrier.wait(timeout=10)
                record,created=record_invoice_payment(organization=self.org,actor=self.user,invoice_id=invoice.pk,
                    amount="25.00",reference=reference,idempotency_key=uuid.uuid4())
                return ("created" if created else "replayed",record.pk)
            except CommerceError as error:
                return ("rejected",str(error))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(pay,["cash-1","cash-2"]))

        self.assertEqual(sum(result[0]=="created" for result in results),1)
        rejected=[result for result in results if result[0]=="rejected"]
        self.assertEqual(len(rejected),1)
        self.assertIn("exceeds",rejected[0][1])
        paid=InvoicePaymentRecord.objects.filter(invoice_id=invoice.pk).aggregate(total=Sum("amount"))["total"]
        self.assertEqual(paid,Decimal("25.00"))
        self.assertLessEqual(paid,invoice.total_amount)

    def test_concurrent_same_key_payment_retry_creates_one_record(self):
        invoice=self._issued_invoice_for_payment_race()
        key=uuid.uuid4()
        barrier=Barrier(2)

        def pay():
            try:
                barrier.wait(timeout=10)
                record,created=record_invoice_payment(organization=self.org,actor=self.user,invoice_id=invoice.pk,
                    amount="8.00",reference="cash receipt",idempotency_key=key)
                return record.pk,created
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:pay(),range(2)))

        self.assertEqual(results[0][0],results[1][0])
        self.assertEqual(sum(created for _,created in results),1)
        self.assertEqual(InvoicePaymentRecord.objects.filter(organization=self.org,idempotency_key=key).count(),1)
