from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from unittest.mock import patch

from accounts.models import Membership, Organization
from .middleware import MODULE_PATHS, module_for_path
from .models import OrganizationModule
from .registry import MODULES
from .services import (
    ModuleConfigurationError,
    enabled_module_codes,
    module_is_enabled,
    module_states,
    set_module_enabled,
    set_module_entitlement,
)


class OrganizationModuleTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="module-owner", password="Module-test-pass-098!", email="owner@example.test")
        self.staff = User.objects.create_user(username="module-staff", password="Module-test-pass-098!", email="staff@example.test")
        self.organization = Organization.objects.create(name="Module workspace")
        Membership.objects.create(user=self.owner, organization=self.organization, role=Membership.Role.OWNER)
        Membership.objects.create(user=self.staff, organization=self.organization, role=Membership.Role.STAFF)
        self.client = Client()

    def test_missing_override_rows_preserve_all_existing_access(self):
        self.assertFalse(OrganizationModule.objects.exists())
        self.assertEqual(enabled_module_codes(self.organization), set(MODULES))
        self.assertTrue(all(row["enabled"] and row["entitled"] for row in module_states(self.organization)))

    def test_settings_are_per_workspace_and_disabled_routes_are_blocked(self):
        other_org = Organization.objects.create(name="Other module workspace")
        other_user = User.objects.create_user(username="other-module-owner", password="Module-test-pass-098!")
        Membership.objects.create(user=other_user, organization=other_org, role=Membership.Role.OWNER)
        set_module_enabled(organization=self.organization, actor=self.owner, code="sales", enabled=False)
        self.assertFalse(module_is_enabled(self.organization, "sales"))
        self.assertTrue(module_is_enabled(other_org, "sales"))

        self.client.force_login(self.owner)
        denied = self.client.get(reverse("enquiry_list"))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied["Cache-Control"], "private, no-store")
        self.assertNotContains(denied, "secret enquiry", status_code=403)

    def test_each_mapped_feature_root_is_guarded(self):
        endpoints = {
            "catalog": "/catalog/products/",
            "inventory": "/inventory/",
            "imports": "/imports/",
            "parties": "/commerce/customers/",
            "reports": "/commerce/reports/",
            "purchasing": "/commerce/purchases/",
            "sales": "/commerce/quotes/",
        }
        self.client.force_login(self.owner)
        for code, path in endpoints.items():
            with self.subTest(module=code):
                OrganizationModule.objects.update_or_create(
                    organization=self.organization, module_code=code, defaults={"is_enabled": False},
                )
                self.assertEqual(self.client.get(path).status_code, 403)

    def test_search_and_dashboard_do_not_surface_disabled_module_records(self):
        from catalog.models import Category
        from catalog.services import create_product
        from commerce.models import SalesEnquiry

        category = Category.objects.create(organization=self.organization, name="Hidden category", code_prefix="HID")
        product = create_product(organization=self.organization, actor=self.owner, category=category,
            name="Shielded product", existing_code="SHIELDEDPRODUCT")
        SalesEnquiry.objects.create(organization=self.organization, subject="Shielded enquiry needle",
            details="Private disabled-module task", created_by=self.owner)
        for code in ("sales", "purchasing", "imports", "reports"):
            set_module_enabled(organization=self.organization, actor=self.owner, code=code, enabled=False)
        set_module_enabled(organization=self.organization, actor=self.owner, code="inventory", enabled=False)
        set_module_enabled(organization=self.organization, actor=self.owner, code="catalog", enabled=False)

        self.client.force_login(self.owner)
        search = self.client.post(reverse("workspace_search"), {"q": "Shielded"})
        self.assertEqual(search.status_code, 200)
        self.assertNotContains(search, "Shielded product")
        self.assertNotContains(search, "Shielded enquiry needle")
        dashboard = self.client.get(reverse("dashboard"))
        self.assertEqual(dashboard.context["product_count"], 0)
        self.assertNotContains(dashboard, "Shielded product")
        self.assertNotContains(dashboard, "Shielded enquiry needle")

    def test_organization_switch_rebuilds_module_access_on_next_request(self):
        other_org = Organization.objects.create(name="Second module workspace")
        Membership.objects.create(user=self.owner, organization=other_org, role=Membership.Role.OWNER)
        set_module_enabled(organization=self.organization, actor=self.owner, code="sales", enabled=False)
        self.client.force_login(self.owner)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertNotIn("sales", dashboard.context["enabled_modules"])
        response = self.client.post(reverse("organization_switch"), {"organization_id": other_org.pk})
        self.assertRedirects(response, reverse("dashboard"))
        dashboard = self.client.get(reverse("dashboard"))
        self.assertIn("sales", dashboard.context["enabled_modules"])
        self.assertEqual(self.client.get(reverse("enquiry_list")).status_code, 200)

    def test_all_tenant_automation_commands_skip_disabled_modules(self):
        from io import StringIO

        set_module_enabled(organization=self.organization, actor=self.owner, code="purchasing", enabled=False)
        with patch("commerce.management.commands.prepare_preferred_reorder_drafts.prepare_preferred_reorder_drafts") as prepare:
            output = StringIO()
            call_command("prepare_preferred_reorder_drafts", stdout=output)
        prepare.assert_not_called()
        self.assertIn("skipped 1 workspace(s) with modules disabled", output.getvalue())

        for code in ("sales", "imports", "reports"):
            set_module_enabled(organization=self.organization, actor=self.owner, code=code, enabled=False)
        set_module_enabled(organization=self.organization, actor=self.owner, code="inventory", enabled=False)
        with patch("inventory.management.commands.reconcile_reorder_alerts.reconcile_reorder_alerts") as reconcile:
            output = StringIO()
            call_command("reconcile_reorder_alerts", stdout=output)
        reconcile.assert_not_called()
        self.assertIn("skipped 1 workspace(s) with inventory disabled", output.getvalue())

    def test_settings_page_owner_access_staff_denied_and_navigation_updates(self):
        settings_url = reverse("module_settings")
        self.client.force_login(self.staff)
        denied = self.client.get(settings_url)
        self.assertRedirects(denied, reverse("dashboard"))

        self.client.force_login(self.owner)
        page = self.client.get(settings_url)
        self.assertContains(page, "Modules")
        self.assertContains(page, "does not connect to a payment provider")
        response = self.client.post(settings_url, {"module_code": "reports", "enabled": "false"})
        self.assertRedirects(response, settings_url)
        self.assertFalse(module_is_enabled(self.organization, "reports"))
        dashboard = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, reverse("operations_report"))
        self.assertContains(dashboard, reverse("module_settings"))

    def test_dependencies_and_core_protection_are_enforced(self):
        with self.assertRaisesMessage(ModuleConfigurationError, "Disable dependent module(s) first"):
            set_module_enabled(organization=self.organization, actor=self.owner, code="catalog", enabled=False)
        with self.assertRaisesMessage(ModuleConfigurationError, "core workspace module is always enabled"):
            set_module_enabled(organization=self.organization, actor=self.owner, code="core", enabled=False)

        for code in ("sales", "purchasing", "imports", "reports"):
            set_module_enabled(organization=self.organization, actor=self.owner, code=code, enabled=False)
        set_module_enabled(organization=self.organization, actor=self.owner, code="inventory", enabled=False)
        set_module_enabled(organization=self.organization, actor=self.owner, code="catalog", enabled=False)
        with self.assertRaisesMessage(ModuleConfigurationError, "Enable required module(s) first"):
            set_module_enabled(organization=self.organization, actor=self.owner, code="inventory", enabled=True)
        set_module_enabled(organization=self.organization, actor=self.owner, code="catalog", enabled=True)
        set_module_enabled(organization=self.organization, actor=self.owner, code="inventory", enabled=True)
        self.assertTrue(module_is_enabled(self.organization, "inventory"))

    def test_entitlement_is_separate_from_activation_and_controls_access(self):
        set_module_entitlement(organization=self.organization, code="sales", entitled=False)
        self.assertFalse(module_is_enabled(self.organization, "sales"))
        with self.assertRaisesMessage(ModuleConfigurationError, "not currently included"):
            set_module_enabled(organization=self.organization, actor=self.owner, code="sales", enabled=True)
        set_module_entitlement(organization=self.organization, code="sales", entitled=True)
        set_module_enabled(organization=self.organization, actor=self.owner, code="sales", enabled=True)
        self.assertTrue(module_is_enabled(self.organization, "sales"))

    def test_every_existing_app_route_root_is_mapped_before_view_execution(self):
        for prefix, code in MODULE_PATHS:
            self.assertEqual(module_for_path(prefix + "probe/"), code)
        self.assertIsNone(module_for_path("/dashboard/"))
        self.assertIsNone(module_for_path("/organizations/modules/"))
        self.assertEqual(module_for_path("/commerce/orders/17/invoices/draft/"), "sales")

    def test_every_feature_urlpattern_is_under_a_guarded_module_prefix(self):
        from catalog.urls import urlpatterns as catalog_urls
        from commerce.urls import urlpatterns as commerce_urls
        from imports.urls import urlpatterns as import_urls
        from inventory.urls import urlpatterns as inventory_urls

        for base, expected, patterns in (
            ("/catalog/", "catalog", catalog_urls),
            ("/inventory/", "inventory", inventory_urls),
            ("/imports/", "imports", import_urls),
            ("/commerce/", None, commerce_urls),
        ):
            for pattern in patterns:
                path = base + pattern.pattern._route
                code = module_for_path(path)
                with self.subTest(path=path):
                    if expected is not None:
                        self.assertEqual(code, expected)
                    else:
                        self.assertIn(code, {"sales", "purchasing", "parties", "reports"},
                            f"Unmapped commerce feature route: {path}")
