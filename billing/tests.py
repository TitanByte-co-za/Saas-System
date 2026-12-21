from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from accounts.models import Organization
from modules.models import OrganizationModule
from modules.services import enabled_module_codes, module_is_enabled
from .models import BillingPlan, OrganizationSubscription, SubscriptionEvent
from .services import (
    SubscriptionError,
    apply_subscription_event,
    reconcile_subscription_lifecycle,
    start_subscription,
)


FULL_MODULES = ["catalog", "inventory", "parties", "sales", "purchasing", "imports", "reports", "communications"]


class SubscriptionLifecycleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="billing-admin", password="Billing-test-pass-098!", is_staff=True, is_superuser=True)
        self.organization = Organization.objects.create(name="Subscription workspace")
        self.full_plan = BillingPlan.objects.create(code="configured-full", name="Configured full plan",
            module_codes=FULL_MODULES, trial_days=14, period_days=30, grace_days=5)
        self.catalog_plan = BillingPlan.objects.create(code="configured-catalog", name="Configured catalogue plan",
            module_codes=["catalog"], trial_days=14, period_days=30, grace_days=0)

    def event(self, key, event_type, payload=None, *, now=None):
        return apply_subscription_event(organization=self.organization, idempotency_key=key,
            event_type=event_type, payload=payload or {}, actor=self.user, now=now)

    def test_plan_validation_requires_known_dependency_complete_modules_and_configured_period(self):
        with self.assertRaises(ValidationError):
            BillingPlan.objects.create(code="bad-module", name="Bad modules", module_codes=["sales"], period_days=30)
        with self.assertRaises(ValidationError):
            BillingPlan.objects.create(code="unknown-module", name="Unknown module", module_codes=["not-a-module"], period_days=30)
        with self.assertRaises(ValidationError):
            BillingPlan.objects.create(code="zero-period", name="Zero period", module_codes=[], period_days=0)
        self.assertIsNone(self.full_plan.price_minor_units)
        self.assertEqual(self.full_plan.currency_code, "")

    def test_start_trial_applies_module_entitlements_and_start_is_idempotent(self):
        now = timezone.now()
        subscription, first_event, created = start_subscription(organization=self.organization,
            plan_code=self.full_plan.code, idempotency_key="start-trial-0001", actor=self.user)
        self.assertTrue(created)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.TRIALING)
        self.assertEqual(subscription.trial_ends_at, subscription.trial_started_at + timedelta(days=14))
        self.assertEqual(enabled_module_codes(self.organization), set(FULL_MODULES) | {"core"})
        self.assertTrue(module_is_enabled(self.organization, "communications"))
        replay, event, created_again = start_subscription(organization=self.organization,
            plan_code=self.full_plan.code, idempotency_key="start-trial-0001", actor=self.user)
        self.assertEqual(replay.pk, subscription.pk)
        self.assertEqual(event.pk, first_event.pk)
        self.assertFalse(created_again)
        self.assertEqual(OrganizationSubscription.objects.filter(organization=self.organization).count(), 1)
        self.assertEqual(SubscriptionEvent.objects.filter(organization=self.organization).count(), 1)
        self.assertLessEqual(abs((subscription.trial_started_at - now).total_seconds()), 1)

    def test_no_trial_pending_keeps_existing_workspace_access_until_activation(self):
        no_trial = BillingPlan.objects.create(code="no-trial-pending", name="No trial pending",
            module_codes=FULL_MODULES, trial_days=0, period_days=30)
        subscription, _, _ = start_subscription(organization=self.organization, plan_code=no_trial.code,
            idempotency_key="start-pending-0001", actor=self.user)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.PENDING)
        self.assertIsNone(subscription.current_period_ends_at)
        self.assertTrue(module_is_enabled(self.organization, "sales"))
        subscription, _, _ = self.event("activate-pending-1", "activate")
        self.assertEqual(subscription.status, OrganizationSubscription.Status.ACTIVE)
        self.assertIsNotNone(subscription.current_period_ends_at)

    def test_one_current_subscription_is_enforced_and_canceled_history_is_retained(self):
        subscription, _, _ = start_subscription(organization=self.organization, plan_code=self.full_plan.code,
            idempotency_key="start-first-0001", actor=self.user)
        with self.assertRaisesMessage(SubscriptionError, "already has a current subscription"):
            start_subscription(organization=self.organization, plan_code=self.catalog_plan.code,
                idempotency_key="start-second-0001", actor=self.user)
        self.event("cancel-immediately-1", "cancel_now")
        later, _, created = start_subscription(organization=self.organization, plan_code=self.catalog_plan.code,
            idempotency_key="start-second-0002", actor=self.user)
        self.assertTrue(created)
        self.assertNotEqual(subscription.pk, later.pk)
        self.assertEqual(OrganizationSubscription.objects.filter(organization=self.organization).count(), 2)
        self.assertEqual(subscription.events.count(), 2)

    def test_simulated_payment_events_switch_plans_and_restore_prior_activation_choices(self):
        subscription, _, _ = start_subscription(organization=self.organization, plan_code=self.full_plan.code,
            idempotency_key="start-full-00001", actor=self.user)
        now = timezone.now()
        subscription, _, _ = self.event("activate-full-0001", "activate", now=now)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.ACTIVE)
        self.assertEqual(subscription.current_period_ends_at, now + timedelta(days=30))
        inventory_state = OrganizationModule.objects.get(organization=self.organization, module_code="inventory")
        inventory_state.is_enabled = False
        inventory_state.save(update_fields=("is_enabled",))

        subscription, event, _ = self.event("switch-basic-0001", "switch_plan", {"plan_code": self.catalog_plan.code}, now=now)
        self.assertEqual(subscription.plan_id, self.catalog_plan.pk)
        self.assertFalse(module_is_enabled(self.organization, "sales"))
        self.assertFalse(module_is_enabled(self.organization, "communications"))
        self.assertTrue(OrganizationModule.objects.get(organization=self.organization, module_code="sales").is_enabled)
        self.assertEqual(event.payload["previous_plan"]["plan_code"], self.full_plan.code)
        self.assertEqual(event.payload["plan"]["plan_code"], self.catalog_plan.code)
        self.assertEqual(subscription.current_period_started_at, now)
        self.assertEqual(subscription.current_period_ends_at, now + timedelta(days=30))

        subscription, _, _ = self.event("switch-full-0001", "switch_plan", {"plan_code": self.full_plan.code}, now=now)
        self.assertEqual(subscription.plan_id, self.full_plan.pk)
        self.assertFalse(module_is_enabled(self.organization, "sales"))
        self.assertFalse(module_is_enabled(self.organization, "inventory"))
        self.assertTrue(OrganizationModule.objects.get(organization=self.organization, module_code="sales").is_enabled)

    def test_grace_expiry_and_event_replay_are_audited_and_never_charge(self):
        subscription, _, _ = start_subscription(organization=self.organization, plan_code=self.full_plan.code,
            idempotency_key="start-grace-0001", actor=self.user)
        start = timezone.now()
        self.event("activate-grace-01", "activate", now=start)
        failed_at = start + timedelta(days=1)
        subscription, failed_event, created = self.event("payment-failure-01", "payment_failed", now=failed_at)
        self.assertTrue(created)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.GRACE)
        self.assertEqual(subscription.grace_ends_at, failed_at + timedelta(days=5))
        self.assertTrue(module_is_enabled(self.organization, "sales"))
        replay, repeated, created_again = self.event("payment-failure-01", "payment_failed", now=failed_at)
        self.assertEqual(replay.pk, subscription.pk)
        self.assertEqual(repeated.pk, failed_event.pk)
        self.assertFalse(created_again)
        with self.assertRaisesMessage(SubscriptionError, "different subscription event"):
            self.event("payment-failure-01", "renew", now=failed_at)

        changed = reconcile_subscription_lifecycle(now=subscription.grace_ends_at + timedelta(seconds=1))
        subscription.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.EXPIRED)
        self.assertFalse(module_is_enabled(self.organization, "sales"))
        self.assertEqual(reconcile_subscription_lifecycle(now=subscription.grace_ends_at + timedelta(seconds=2)), 0)
        self.assertEqual(SubscriptionEvent.objects.filter(organization=self.organization).count(), 4)

    def test_cancellation_at_period_end_keeps_access_until_the_configured_period_expires(self):
        subscription, _, _ = start_subscription(organization=self.organization, plan_code=self.catalog_plan.code,
            idempotency_key="start-cancel-0001", actor=self.user)
        now = timezone.now()
        subscription, _, _ = self.event("activate-cancel-1", "activate", now=now)
        self.event("cancel-schedule-1", "cancel_at_period_end", now=now)
        subscription.refresh_from_db()
        self.assertTrue(subscription.cancel_at_period_end)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.ACTIVE)
        self.assertTrue(module_is_enabled(self.organization, "catalog"))
        changed = reconcile_subscription_lifecycle(now=subscription.current_period_ends_at + timedelta(seconds=1))
        subscription.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.CANCELED)
        self.assertFalse(module_is_enabled(self.organization, "catalog"))
        self.assertEqual(subscription.events.count(), 4)

    def test_zero_grace_past_due_cancellation_is_processed_at_period_end(self):
        subscription, _, _ = start_subscription(organization=self.organization, plan_code=self.catalog_plan.code,
            idempotency_key="start-zero-grace-01", actor=self.user)
        started = timezone.now()
        subscription, _, _ = self.event("activate-zero-grace-1", "activate", now=started)
        period_end = subscription.current_period_ends_at
        failed_at = started + timedelta(days=1)
        subscription, _, _ = self.event("payment-failure-zero-1", "payment_failed", now=failed_at)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.PAST_DUE)
        self.assertFalse(module_is_enabled(self.organization, "catalog"))

        # A past-due state without a cancellation request remains available for
        # a manual renewal; setting cancellation schedules closure at period end.
        self.assertEqual(reconcile_subscription_lifecycle(now=period_end + timedelta(seconds=1)), 0)
        subscription.refresh_from_db()
        self.assertEqual(subscription.status, OrganizationSubscription.Status.PAST_DUE)
        self.event("cancel-past-due-01", "cancel_at_period_end", now=failed_at)

        changed = reconcile_subscription_lifecycle(now=period_end + timedelta(seconds=1))
        subscription.refresh_from_db()
        self.assertEqual(changed, 1)
        self.assertEqual(subscription.status, OrganizationSubscription.Status.CANCELED)
        self.assertFalse(subscription.cancel_at_period_end)
        self.assertIsNotNone(subscription.canceled_at)
        replacement, _, created = start_subscription(organization=self.organization, plan_code=self.catalog_plan.code,
            idempotency_key="start-zero-grace-next", actor=self.user)
        self.assertTrue(created)
        self.assertNotEqual(subscription.pk, replacement.pk)

    def test_lifecycle_sweep_skips_stale_candidate_and_continues_other_workspaces(self):
        now = timezone.now()
        first_org = self.organization
        second_org = Organization.objects.create(name="Second due workspace")
        first, _, _ = start_subscription(organization=first_org, plan_code=self.full_plan.code,
            idempotency_key="start-due-first-01")
        second, _, _ = start_subscription(organization=second_org, plan_code=self.full_plan.code,
            idempotency_key="start-due-second-1")
        # Expired trial boundaries make both rows eligible in the initial
        # snapshot. The first candidate then behaves like a concurrent renewal
        # that wins after the snapshot and makes only that candidate stale.
        OrganizationSubscription.objects.filter(pk__in=(first.pk, second.pk)).update(
            trial_started_at=now - timedelta(days=1),
            trial_ends_at=now - timedelta(minutes=1),
            current_period_started_at=now - timedelta(days=1),
            current_period_ends_at=now - timedelta(minutes=1))
        from . import services
        real_apply = services.apply_subscription_event
        calls = {"count": 0}

        def skip_first(**kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                # Simulate a valid renewal winning after the due snapshot but
                # before the stale expiry event obtains its row lock.
                real_apply(organization=first_org, idempotency_key="renew-stale-candidate-1",
                    event_type="renew", now=now)
            return real_apply(**kwargs)

        with patch("billing.services.apply_subscription_event", side_effect=skip_first):
            changed = reconcile_subscription_lifecycle(now=now)
        self.assertEqual(changed, 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, OrganizationSubscription.Status.ACTIVE)
        self.assertEqual(second.status, OrganizationSubscription.Status.EXPIRED)

    def test_event_history_is_immutable_and_tenant_scoped(self):
        subscription, event, _ = start_subscription(organization=self.organization, plan_code=self.full_plan.code,
            idempotency_key="start-immut-0001", actor=self.user)
        event.to_status = "canceled"
        with self.assertRaisesMessage(TypeError, "immutable"):
            event.save()
        with self.assertRaisesMessage(TypeError, "immutable"):
            event.delete()
        with self.assertRaisesMessage(TypeError, "immutable"):
            SubscriptionEvent.objects.filter(pk=event.pk).update(to_status="canceled")
        with self.assertRaisesMessage(TypeError, "immutable"):
            SubscriptionEvent.objects.filter(pk=event.pk).delete()

        other = Organization.objects.create(name="Other subscription tenant")
        with self.assertRaisesMessage(SubscriptionError, "no current subscription"):
            apply_subscription_event(organization=other, idempotency_key="foreign-event-01", event_type="activate")
        self.assertEqual(SubscriptionEvent.objects.filter(organization=other).count(), 0)

    def test_platform_provisioning_screen_is_superuser_only_and_explicitly_no_charge(self):
        url = reverse("billing_platform_provisioning")
        staff = User.objects.create_user(username="ordinary-staff", password="Billing-test-pass-098!", is_staff=True)
        client = Client()
        client.force_login(staff)
        self.assertEqual(client.get(url).status_code, 403)
        client.force_login(self.user)
        page = client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "does not connect to a provider")
        response = client.post(url, {"organization_id": self.organization.pk, "plan_code": self.full_plan.code,
            "action": "start", "idempotency_key": "admin-screen-start-1"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(OrganizationSubscription.objects.get(organization=self.organization).status,
            OrganizationSubscription.Status.TRIALING)

    def test_billing_admin_is_superuser_only_and_workspace_status_is_tenant_scoped(self):
        from django.contrib import admin
        from django.test import RequestFactory
        from .admin import BillingPlanAdmin, OrganizationSubscriptionAdmin, SubscriptionEventAdmin

        staff = User.objects.create_user(username="billing-view-staff", password="Billing-test-pass-098!", is_staff=True)
        request = RequestFactory().get("/admin/")
        request.user = staff
        for model, model_admin in ((BillingPlan, BillingPlanAdmin),
                                   (OrganizationSubscription, OrganizationSubscriptionAdmin),
                                   (SubscriptionEvent, SubscriptionEventAdmin)):
            registered = admin.site._registry.get(model)
            instance = registered or model_admin(model, admin.site)
            self.assertFalse(instance.has_module_permission(request))
            self.assertFalse(instance.has_view_permission(request))

        owner = User.objects.create_user(username="workspace-owner", password="Billing-test-pass-098!")
        from accounts.models import Membership
        Membership.objects.create(user=owner, organization=self.organization, role=Membership.Role.OWNER)
        other_org = Organization.objects.create(name="Private tenant")
        other_plan = BillingPlan.objects.create(code="tenant-private-plan", name="Private plan",
            module_codes=["catalog"], period_days=30, trial_days=14)
        start_subscription(organization=other_org, plan_code=other_plan.code, idempotency_key="other-tenant-start1")
        client = Client()
        client.force_login(owner)
        response = client.get(reverse("module_settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No subscription has been provisioned")
        self.assertNotContains(response, "Private plan")

    def test_invalid_event_payload_and_type_fail_closed_without_history(self):
        start_subscription(organization=self.organization, plan_code=self.full_plan.code,
            idempotency_key="start-validation-1")
        for event_type, payload in (("unrecognized", {}), ("activate", {"bad": object()}),
                                    ("activate", {"too_large": "x" * 17_000}), ("activate", {"number": float("nan")})):
            with self.assertRaises(SubscriptionError):
                self.event("invalid-event-key-" + str(len(SubscriptionEvent.objects.filter(organization=self.organization))),
                    event_type, payload)
        self.assertEqual(SubscriptionEvent.objects.filter(organization=self.organization).count(), 1)


@skipUnlessDBFeature("has_select_for_update")
class SubscriptionStartConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_concurrent_subscription_starts_create_only_one_current_subscription(self):
        organization = Organization.objects.create(name="Parallel subscription workspace")
        plan = BillingPlan.objects.create(code="parallel-configured", name="Parallel configured",
            module_codes=["catalog"], trial_days=7, period_days=30)
        barrier = Barrier(2)

        def start(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    subscription, event, created = start_subscription(
                        organization=organization,
                        plan_code=plan.code,
                        idempotency_key=f"parallel-subscription-{index}",
                    )
                    return ("created", subscription.pk, event.pk, created)
                except SubscriptionError:
                    return ("rejected", None, None, False)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, (1, 2)))
        self.assertEqual(sum(result[0] == "created" for result in results), 1)
        self.assertEqual(sum(result[0] == "rejected" for result in results), 1)
        self.assertEqual(OrganizationSubscription.objects.filter(organization=organization,
            status__in=OrganizationSubscription.ACTIVE_STATES).count(), 1)
        self.assertEqual(SubscriptionEvent.objects.filter(organization=organization,
            event_type="subscription_started").count(), 1)
