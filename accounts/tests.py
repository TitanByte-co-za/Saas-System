from django.contrib.auth.models import User
import uuid
from django.core import mail
from django.core.management import call_command
from django.core.mail.backends.base import BaseEmailBackend
import hashlib
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.db import close_old_connections, connections
from urllib.parse import urlparse
from datetime import timedelta
from django.utils import timezone
from django.urls import reverse
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from .models import EmailChangeVerification, LoginAttempt, Membership, Organization, OrganizationInvitation, PasswordResetThrottle
from .services import InvitationError, create_invitation, accept_invitation


class BrokenResetBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        raise OSError("test backend failure with private-address@example.test")

class RejectingSignupBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        return 0


class AccountEmailChangeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="old@example.test", email="old@example.test", password="Strong-Existing-Password-578!")
        self.client.force_login(self.user)

    @override_settings(ACCOUNT_EMAIL_CHANGE_ENABLED=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="test@example.test")
    def test_change_requires_password_and_one_time_email_confirmation_post(self):
        response = self.client.post(reverse("account_email_change"), {"email": "new@example.test", "password": "Strong-Existing-Password-578!"})
        self.assertRedirects(response, reverse("account_email_change_sent"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["new@example.test"])
        url = next(line.strip() for line in mail.outbox[0].body.splitlines() if "/account/email/change/confirm/" in line)
        path = urlparse(url).path
        self.assertTrue(path.startswith("/account/email/change/confirm/"))
        confirm = self.client.post(path)
        self.assertRedirects(confirm, reverse("account_email_change_done"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "new@example.test")
        self.assertEqual(self.user.username, "new@example.test")
        self.assertEqual(self.client.post(path).status_code, 400)

    @override_settings(ACCOUNT_EMAIL_CHANGE_ENABLED=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="test@example.test")
    def test_wrong_password_and_get_link_scan_do_not_change_address(self):
        response = self.client.post(reverse("account_email_change"), {"email": "new@example.test", "password": "wrong"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(EmailChangeVerification.objects.exists())
        self.client.post(reverse("account_email_change"), {"email": "new@example.test", "password": "Strong-Existing-Password-578!"})
        url = next(line.strip() for line in mail.outbox[0].body.splitlines() if "/account/email/change/confirm/" in line)
        path = urlparse(url).path
        self.client.get(path)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old@example.test")


    @override_settings(ACCOUNT_EMAIL_CHANGE_ENABLED=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="test@example.test")
    def test_duplicate_target_and_expired_link_leave_account_unchanged(self):
        User.objects.create_user(username="taken@example.test", email="taken@example.test", password="other")
        response = self.client.post(reverse("account_email_change"), {"email": "taken@example.test", "password": "Strong-Existing-Password-578!"})
        self.assertContains(response, "already used")
        self.assertEqual(len(mail.outbox), 0)
        self.client.post(reverse("account_email_change"), {"email": "new@example.test", "password": "Strong-Existing-Password-578!"})
        verification = EmailChangeVerification.objects.get()
        EmailChangeVerification.objects.filter(pk=verification.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        path = urlparse(next(line.strip() for line in mail.outbox[0].body.splitlines() if "/account/email/change/confirm/" in line)).path
        self.assertEqual(self.client.post(path).status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old@example.test")


@skipUnlessDBFeature("has_select_for_update")
@override_settings(ACCOUNT_EMAIL_CHANGE_ENABLED=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="test@example.test")
class AccountEmailChangeConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user=User.objects.create_user(username="race-old@example.test",email="race-old@example.test",
            password="Strong-Existing-Password-578!")

    def test_concurrent_requests_leave_exactly_one_confirmable_pending_link(self):
        barrier=Barrier(2)

        def request_change(email):
            close_old_connections()
            try:
                user=User.objects.get(pk=self.user.pk)
                client=Client()
                client.force_login(user)
                barrier.wait(timeout=5)
                response=client.post(reverse("account_email_change"),{
                    "email":email,"password":"Strong-Existing-Password-578!"})
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses=list(pool.map(request_change,["race-one@example.test","race-two@example.test"]))
        self.assertEqual(statuses,[302,302])
        pending=EmailChangeVerification.objects.filter(user=self.user,consumed_at__isnull=True)
        self.assertEqual(pending.count(),1)
        email_links=[next(line.strip() for line in message.body.splitlines()
            if "/account/email/change/confirm/" in line) for message in mail.outbox]
        results=[]
        for url in email_links:
            client=Client()
            results.append(client.post(urlparse(url).path).status_code)
        self.assertEqual(sorted(results),[302,400])

class SignupTests(TestCase):
    def test_signup_creates_owner_and_tenant(self):
        response = self.client.post(reverse("signup"), {"name": "A User", "email": "a@example.com", "organization": "Alpha Store", "password": "A-Strong-Example-Passphrase-443!"})
        self.assertRedirects(response, reverse("dashboard"))
        user = User.objects.get(username="a@example.com")
        member = Membership.objects.get(user=user)
        self.assertEqual(member.role, Membership.Role.OWNER)
        self.assertEqual(member.organization.name, "Alpha Store")

    def test_signup_rejects_weak_password(self):
        response = self.client.post(reverse("signup"), {"name": "A User", "email": "a@example.com", "organization": "Alpha Store", "password": "password"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="a@example.com").exists())

    def test_signup_is_unavailable_when_public_registration_is_disabled(self):
        with override_settings(PUBLIC_SIGNUP_ENABLED=False):
            response = self.client.get(reverse("signup"))
        self.assertEqual(response.status_code, 404)

    def test_signup_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(reverse("signup"), {"name": "A User", "email": "a@example.com", "organization": "Alpha Store", "password": "A-Strong-Example-Passphrase-443!"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.exists())

    def test_long_email_is_rejected_before_user_creation(self):
        address = "a" * 140 + "@example.com"
        response = self.client.post(reverse("signup"), {"name": "A User", "email": address, "organization": "Alpha Store", "password": "A-Strong-Example-Passphrase-443!"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.exists())


@override_settings(
    ACCOUNT_RECOVERY_EMAIL_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="TitanByte test <no-reply@example.test>",
    PASSWORD_RESET_TIMEOUT=3600,
)
class PasswordRecoveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="recover@example.test", email="recover@example.test", password="Original-Strong-Passphrase-924!")
        self.url = reverse("password_reset")

    def request_reset(self, email="recover@example.test"):
        return self.client.post(self.url, {"email": email})

    def test_valid_reset_is_single_use_and_changes_password(self):
        self.assertIn("no-store", self.client.get(self.url)["Cache-Control"])
        response = self.request_reset()
        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].from_email, "TitanByte test <no-reply@example.test>")
        import re
        match = re.search(r"http://testserver(/account/password/reset/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/", mail.outbox[0].body)
        self.assertIsNotNone(match)
        reset_url = match.group(1) + "/"
        confirm = self.client.get(reset_url, follow=True)
        self.assertContains(confirm, "Choose a new password")
        self.assertIn("no-store", confirm["Cache-Control"])
        self.assertIn("no-store", confirm["Cache-Control"])
        set_password_url = confirm.request["PATH_INFO"]
        response = self.client.post(set_password_url, {
            "new_password1":"Replacement-Strong-Passphrase-837!",
            "new_password2":"Replacement-Strong-Passphrase-837!",
        })
        self.assertRedirects(response, reverse("password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Replacement-Strong-Passphrase-837!"))
        reused = self.client.get(reset_url, follow=True)
        self.assertContains(reused, "invalid, expired, or already used")
        self.assertIn("no-store", reused["Cache-Control"])
        self.assertIn("no-store", self.client.get(reverse("password_reset_complete"))["Cache-Control"])

    def test_disabling_recovery_invalidates_an_already_issued_link(self):
        import re
        self.request_reset()
        match = re.search(r"http://testserver(/account/password/reset/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/", mail.outbox[0].body)
        reset_url = match.group(1) + "/"
        confirmation = self.client.get(reset_url, follow=True)
        self.assertContains(confirmation, "Choose a new password")
        set_password_url = confirmation.request["PATH_INFO"]
        with override_settings(ACCOUNT_RECOVERY_EMAIL_ENABLED=False):
            response = self.client.post(set_password_url, {
                "new_password1":"Replacement-Strong-Passphrase-837!",
                "new_password2":"Replacement-Strong-Passphrase-837!",
            })
        self.assertEqual(response.status_code, 503)
        self.assertIn("no-store", response["Cache-Control"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Original-Strong-Passphrase-924!"))

    @override_settings(EMAIL_BACKEND="accounts.tests.BrokenResetBackend")
    def test_delivery_failure_keeps_generic_response(self):
        with self.assertLogs("accounts.password_recovery", level="ERROR") as captured:
            response = self.request_reset()
        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertIn("OSError", captured.output[0])
        self.assertNotIn("private-address@example.test", captured.output[0])

    @override_settings(EMAIL_BACKEND="accounts.tests.RejectingSignupBackend")
    def test_silent_zero_message_delivery_is_logged_as_failure(self):
        with self.assertLogs("accounts.password_recovery",level="ERROR") as captured:
            response=self.request_reset()
        self.assertRedirects(response,reverse("password_reset_done"))
        self.assertIn("RuntimeError",captured.output[0])
        self.assertNotIn(self.user.email,captured.output[0])

    def test_kill_switch_blocks_existing_token_on_get_and_post(self):
        import re
        self.request_reset()
        match = re.search(r"http://testserver(/account/password/reset/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/", mail.outbox[0].body)
        self.assertIsNotNone(match)
        confirm = self.client.get(match.group(1) + "/", follow=True)
        set_password_url = confirm.request["PATH_INFO"]
        with override_settings(ACCOUNT_RECOVERY_EMAIL_ENABLED=False):
            get_response = self.client.get(set_password_url)
            post_response = self.client.post(set_password_url, {
                "new_password1":"Replacement-Strong-Passphrase-837!",
                "new_password2":"Replacement-Strong-Passphrase-837!",
            })
        self.assertEqual(get_response.status_code, 503)
        self.assertEqual(post_response.status_code, 503)
        self.assertIn("no-store", get_response["Cache-Control"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Original-Strong-Passphrase-924!"))

    def test_unknown_email_has_same_public_response_and_sends_no_email(self):
        known = self.request_reset()
        unknown = self.request_reset("not-an-account@example.test")
        self.assertEqual(known.status_code, unknown.status_code)
        known_page = self.client.get(known.url)
        unknown_page = self.client.get(unknown.url)
        self.assertEqual(known_page.content, unknown_page.content)
        self.assertContains(known_page, "If an active account matches")
        self.assertIn("no-store", known_page["Cache-Control"])
        self.assertEqual(len(mail.outbox), 1)

    def test_expired_reset_token_is_rejected(self):
        from datetime import timedelta
        from unittest.mock import patch
        from django.contrib.auth.tokens import default_token_generator
        import re
        self.request_reset()
        match = re.search(r"http://testserver(/account/password/reset/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/", mail.outbox[0].body)
        self.assertIsNotNone(match)
        reset_url = match.group(1) + "/"
        future = (timezone.now() + timedelta(days=4)).replace(tzinfo=None)
        with patch.object(default_token_generator, "_now", return_value=future):
            response = self.client.get(reset_url)
        self.assertContains(response, "invalid, expired, or already used")

    def test_recovery_pages_are_not_cached(self):
        import re
        form_page = self.client.get(self.url)
        self.request_reset()
        match = re.search(r"http://testserver(/account/password/reset/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)/", mail.outbox[0].body)
        self.assertIsNotNone(match)
        confirm_page = self.client.get(match.group(1) + "/", follow=True)
        done_page = self.client.get(reverse("password_reset_done"))
        complete_page = self.client.get(reverse("password_reset_complete"))
        for response in (form_page, confirm_page, done_page, complete_page):
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(response["Referrer-Policy"], "no-referrer")

    def test_requests_are_throttled_per_email_without_revealing_account_status(self):
        responses = [self.request_reset() for _ in range(4)]
        self.assertTrue(all(response.status_code == 302 for response in responses))
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(PasswordResetThrottle.objects.count(), 2)
        self.assertEqual(max(PasswordResetThrottle.objects.values_list("attempts", flat=True)), 3)
        self.assertEqual(LoginAttempt.objects.filter(kind=LoginAttempt.Kind.LOGIN).count(), 0)

    def test_requests_are_also_limited_by_source_address(self):
        responses = [self.request_reset()]
        responses.extend(self.request_reset(f"unknown-{index}@example.test") for index in range(19))
        responses.append(self.request_reset())
        self.assertTrue(all(response.status_code == 302 for response in responses))
        self.assertEqual(max(PasswordResetThrottle.objects.values_list("attempts", flat=True)), 20)
        self.assertEqual(len(mail.outbox), 1)

    def test_unusable_password_account_is_not_sent_a_reset(self):
        User.objects.create_user(username="service@example.test", email="service@example.test", password=None)
        response = self.request_reset("service@example.test")
        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(mail.outbox, [])

    @override_settings(ACCOUNT_RECOVERY_EMAIL_ENABLED=False)
    def test_recovery_is_explicitly_disabled_until_email_is_configured(self):
        page = self.client.get(self.url)
        self.assertContains(page, "not configured")
        response = self.request_reset()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(mail.outbox, [])


@override_settings(
    PUBLIC_SIGNUP_ENABLED=True,
    PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED=True,
    SIGNUP_VERIFICATION_TIMEOUT=3600,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="TitanByte test <no-reply@example.test>",
)
class VerifiedPublicSignupTests(TestCase):
    def setUp(self):
        self.url=reverse("signup")
        self.data={"name":"New Owner","email":"new-owner@example.test","organization":"New Workspace",
            "password":"Strong-New-Owner-Passphrase-723!"}

    def request_signup(self,**changes):
        return self.client.post(self.url,{**self.data,**changes})

    def test_password_length_is_bounded_before_password_validators_run(self):
        from unittest.mock import patch
        payload={**self.data,"password":"x"*257}
        with patch("accounts.forms.password_validation.validate_password") as validate_password:
            response=self.client.post(self.url,payload)
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"Ensure this value has at most 256 characters",status_code=200)
        validate_password.assert_not_called()
        self.assertFalse(PasswordResetThrottle.objects.exists())

    def verification_path(self,email="new-owner@example.test"):
        message=next(item for item in mail.outbox if email in item.to)
        import re
        match=re.search(r"http://testserver(/signup/verify/[A-Za-z0-9_-]+)/",message.body)
        self.assertIsNotNone(match)
        return match.group(1)+"/"

    def test_account_and_tenant_are_created_only_after_explicit_post_confirmation(self):
        response=self.client.get(self.url)
        self.assertIn("no-store",response["Cache-Control"])
        self.assertIn("no-referrer",response["Referrer-Policy"])
        response=self.request_signup()
        self.assertRedirects(response,reverse("signup_verification_sent"))
        self.assertEqual(len(mail.outbox),1)
        self.assertEqual(mail.outbox[0].from_email,"TitanByte test <no-reply@example.test>")
        self.assertFalse(User.objects.filter(username=self.data["email"]).exists())
        self.assertFalse(Organization.objects.filter(name=self.data["organization"]).exists())
        from .models import SignupVerification
        pending=SignupVerification.objects.get(email=self.data["email"])
        self.assertNotEqual(pending.password_hash,self.data["password"])
        self.assertNotIn(pending.token_hash,mail.outbox[0].body)
        token_path=self.verification_path()
        confirmation=self.client.get(token_path)
        self.assertEqual(confirmation.status_code,200)
        self.assertIn("no-store",confirmation["Cache-Control"])
        self.assertIn("no-referrer",confirmation["Referrer-Policy"])
        self.assertFalse(User.objects.filter(username=self.data["email"]).exists())
        response=self.client.post(token_path)
        self.assertRedirects(response,reverse("dashboard"))
        self.assertIn("no-store",response["Cache-Control"])
        self.assertIn("no-referrer",response["Referrer-Policy"])
        user=User.objects.get(username=self.data["email"])
        self.assertTrue(user.check_password(self.data["password"]))
        self.assertFalse(SignupVerification.objects.filter(pk=pending.pk).exists())
        organization=Organization.objects.get(name=self.data["organization"])
        membership=Membership.objects.get(user=user,organization=organization)
        self.assertEqual(membership.role,Membership.Role.OWNER)
        self.assertEqual(self.client.session["organization_id"],organization.pk)
        replay=self.client.get(token_path)
        self.assertEqual(replay.status_code,400)
        self.assertContains(replay,"invalid, expired, or already used",status_code=400)
        self.assertEqual(User.objects.filter(email=self.data["email"]).count(),1)
        self.assertEqual(Organization.objects.filter(name=self.data["organization"]).count(),1)

    def test_get_does_not_consume_token_and_expired_link_cannot_create_account(self):
        from unittest.mock import patch
        from django.utils import timezone
        from .models import SignupVerification
        from datetime import timedelta
        self.request_signup()
        token_path=self.verification_path()
        for _ in range(2):
            self.assertEqual(self.client.get(token_path).status_code,200)
        pending=SignupVerification.objects.get(email=self.data["email"])
        SignupVerification.objects.filter(pk=pending.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        response=self.client.post(token_path)
        self.assertEqual(response.status_code,400)
        self.assertFalse(User.objects.filter(email=self.data["email"]).exists())

    def test_existing_address_and_new_address_have_same_response_and_only_new_address_is_emailed(self):
        User.objects.create_user(username="taken@example.test",email="taken@example.test",password="Existing-Owner-Passphrase-721!")
        known=self.request_signup(email="taken@example.test")
        unknown=self.request_signup(email="available@example.test")
        self.assertEqual(known.status_code,unknown.status_code)
        known_page=self.client.get(known.url)
        unknown_page=self.client.get(unknown.url)
        self.assertEqual(known_page.content,unknown_page.content)
        self.assertContains(known_page,"If this address can be registered")
        self.assertEqual(len(mail.outbox),1)
        self.assertEqual(mail.outbox[0].to,["available@example.test"])

    def test_name_longer_than_user_first_name_storage_is_rejected_before_email(self):
        response=self.request_signup(name="n"*151)
        self.assertEqual(response.status_code,200)
        self.assertEqual(mail.outbox,[])
        self.assertFalse(User.objects.exists())

    def test_verification_email_failure_is_generic_and_does_not_leave_pending_secret(self):
        with override_settings(EMAIL_BACKEND="accounts.tests.BrokenResetBackend"):
            with self.assertLogs("accounts.signup_verification",level="ERROR") as captured:
                response=self.request_signup()
        self.assertRedirects(response,reverse("signup_verification_sent"))
        self.assertIn("OSError",captured.output[0])
        self.assertNotIn(self.data["email"],captured.output[0])
        from .models import SignupVerification
        self.assertFalse(SignupVerification.objects.filter(email=self.data["email"]).exists())

    def test_silent_zero_message_delivery_is_treated_as_failure(self):
        from .models import SignupVerification
        with override_settings(EMAIL_BACKEND="accounts.tests.RejectingSignupBackend"):
            with self.assertLogs("accounts.signup_verification",level="ERROR") as captured:
                response=self.request_signup()
        self.assertRedirects(response,reverse("signup_verification_sent"))
        self.assertIn("RuntimeError",captured.output[0])
        self.assertFalse(SignupVerification.objects.filter(email=self.data["email"]).exists())

    def test_signup_requests_are_throttled_per_email_and_source_address(self):
        from .models import SignupVerification
        email_attempts=[self.request_signup() for _ in range(4)]
        self.assertTrue(all(response.status_code==302 for response in email_attempts))
        self.assertEqual(len(mail.outbox),3)
        self.assertEqual(SignupVerification.objects.count(),3)
        mail.outbox.clear()
        SignupVerification.objects.all().delete()
        PasswordResetThrottle.objects.all().delete()
        source_attempts=[self.request_signup(email=f"address-{index}@example.test") for index in range(21)]
        self.assertTrue(all(response.status_code==302 for response in source_attempts))
        self.assertEqual(len(mail.outbox),20)
        self.assertEqual(SignupVerification.objects.count(),20)
        bucket_count=PasswordResetThrottle.objects.count()
        self.request_signup(email="blocked-after-ip-limit@example.test")
        self.assertEqual(PasswordResetThrottle.objects.count(),bucket_count)


@override_settings(
    PUBLIC_SIGNUP_ENABLED=True,
    PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED=True,
    SIGNUP_VERIFICATION_TIMEOUT=3600,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="TitanByte test <no-reply@example.test>",
)
class VerifiedSignupConcurrencyTests(TransactionTestCase):
    reset_sequences=True

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_valid_tokens_for_one_email_create_only_one_workspace(self):
        data={"name":"Concurrent Owner","email":"concurrent-owner@example.test",
            "organization":"Concurrent Workspace","password":"Strong-Concurrent-Owner-Passphrase-781!"}
        client=Client()
        for _ in range(2):
            self.assertEqual(client.post(reverse("signup"),data).status_code,302)
        self.assertEqual(len(mail.outbox),2)
        import re
        paths=[]
        for message in mail.outbox:
            match=re.search(r"http://testserver(/signup/verify/[A-Za-z0-9_-]+)/",message.body)
            self.assertIsNotNone(match)
            paths.append(match.group(1)+"/")
        start=Barrier(2)
        def confirm(path):
            close_old_connections()
            try:
                start.wait(timeout=10)
                return Client().post(path).status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses=list(pool.map(confirm,paths))
        self.assertEqual(sorted(statuses),[302,400])
        self.assertEqual(User.objects.filter(email=data["email"]).count(),1)
        self.assertEqual(Organization.objects.filter(name=data["organization"]).count(),1)
        user=User.objects.get(email=data["email"])
        self.assertEqual(Membership.objects.filter(user=user,organization__name=data["organization"]).count(),1)
        from .models import SignupVerification
        self.assertFalse(SignupVerification.objects.filter(email=data["email"]).exists())

class PasswordResetThrottleConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    @skipUnlessDBFeature("has_select_for_update")
    def test_parallel_reset_requests_cannot_exceed_source_address_limit(self):
        from accounts.views import _login_digest, _password_reset_throttled
        shared_ip = _login_digest("reset-address", "192.0.2.80")
        start = Barrier(24)

        def run(index):
            close_old_connections()
            try:
                start.wait(timeout=15)
                return not _password_reset_throttled(
                    email_hash=_login_digest("reset-email", f"parallel-{index}@example.test"),
                    ip_hash=shared_ip,
                    now=timezone.now(),
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=24) as pool:
            accepted = list(pool.map(run, range(24)))
        self.assertEqual(sum(accepted), 20)
        self.assertEqual(PasswordResetThrottle.objects.get(key=shared_ip).attempts, 20)


class PasswordResetThrottleCleanupTests(TestCase):
    def test_expired_reset_hashes_and_signup_credentials_are_purged(self):
        now = timezone.now()
        old = PasswordResetThrottle.objects.create(key="a"*64,window_started_at=now-timedelta(days=2),attempts=1)
        current = PasswordResetThrottle.objects.create(key="b"*64,window_started_at=now,attempts=2)
        PasswordResetThrottle.objects.filter(pk=old.pk).update(updated_at=now-timedelta(hours=25))
        from .models import SignupVerification
        expired=SignupVerification.objects.create(email="expired-signup@example.test",first_name="Expired",
            organization_name="Expired Workspace",password_hash="pbkdf2_sha256$...",token_hash="c"*64,
            expires_at=now-timedelta(seconds=1))
        call_command("purge_expired_password_reset_throttles",verbosity=0)
        self.assertFalse(PasswordResetThrottle.objects.filter(pk=old.pk).exists())
        self.assertTrue(PasswordResetThrottle.objects.filter(pk=current.pk).exists())
        self.assertFalse(SignupVerification.objects.filter(pk=expired.pk).exists())

class DashboardSetupTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username="dashboard-owner",password="test-pass-12345")
        self.organization=Organization.objects.create(name="Dashboard tenant")
        self.membership=Membership.objects.create(user=self.user,organization=self.organization,role=Membership.Role.OWNER)
        self.client.force_login(self.user)

    def test_dashboard_guides_new_workspace_to_the_next_setup_step(self):
        from catalog.models import Category, StockLocation
        from catalog.services import create_product
        from inventory.services import apply_stock_transaction
        import uuid
        from decimal import Decimal
        url=reverse("dashboard")
        response=self.client.get(url)
        self.assertContains(response,"adding a product category")
        self.assertNotContains(response,"Receive opening stock")
        category=Category.objects.create(organization=self.organization,name="Parts",code_prefix="PAR")
        self.assertContains(self.client.get(url),"Add a stock location")
        location=StockLocation.objects.create(organization=self.organization,name="Main",code="MAIN")
        self.assertContains(self.client.get(url),"Add your first product")
        product=create_product(organization=self.organization,actor=self.user,category=category,name="Filter")
        self.assertContains(self.client.get(url),"Record your starting stock")
        apply_stock_transaction(organization=self.organization,actor=self.user,product_id=product.pk,kind="receive",
            changes=[(location,Decimal("3"))],reason="Opening stock",idempotency_key=uuid.uuid4())
        active=self.client.get(url)
        self.assertContains(active,"Common stock tasks")
        self.assertContains(active,"Start a stocktake")
        self.assertNotContains(active,"Add a category")

    def test_read_only_member_gets_no_catalogue_setup_action(self):
        self.membership.role=Membership.Role.READ_ONLY
        self.membership.save(update_fields=("role",))
        response=self.client.get(reverse("dashboard"))
        self.assertContains(response,"Ask a workspace manager to complete setup.")
        self.assertNotContains(response,'href="/catalog/categories/new/"')
        self.assertNotContains(response,'href="/commerce/quotes/new/"')

    def test_workspace_queues_use_tenant_records_and_dashboard_get_is_read_only(self):
        from uuid import uuid4
        from catalog.models import Category, StockLocation
        from catalog.services import create_product
        from commerce.models import DispatchRequest, Party, PurchaseOrder, PurchaseOrderLine, Quote, SalesOrder, SupplierReturn, SupplierReturnLine
        from inventory.models import ReorderAlert, Stocktake
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Queue Customer")
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Queue Supplier")
        location=StockLocation.objects.create(organization=self.organization,name="Queue Warehouse",code="QUE")
        category=Category.objects.create(organization=self.organization,name="Queue parts",code_prefix="QUP")
        quote=Quote.objects.create(organization=self.organization,customer=customer,created_by=self.user)
        order=SalesOrder.objects.create(organization=self.organization,customer=customer,location=location,created_by=self.user)
        PurchaseOrder.objects.create(organization=self.organization,supplier=supplier,location=location,created_by=self.user)
        stocktake=Stocktake.objects.create(organization=self.organization,location=location,created_by=self.user)
        sent_quote=Quote.objects.create(organization=self.organization,customer=customer,created_by=self.user,status=Quote.Status.SENT)
        from datetime import timedelta
        from django.utils import timezone
        Quote.objects.filter(pk=sent_quote.pk).update(created_at=timezone.now()-timedelta(days=8))
        approved_po=PurchaseOrder.objects.create(organization=self.organization,supplier=supplier,location=location,
            created_by=self.user,status=PurchaseOrder.Status.APPROVED,
            expected_delivery_date=timezone.localdate()-timedelta(days=1))
        product=create_product(organization=self.organization,actor=self.user,category=category,name="Queue product")
        PurchaseOrderLine.objects.create(order=approved_po,product=product,quantity=4)
        returned_line=PurchaseOrderLine.objects.create(order=approved_po,product=create_product(organization=self.organization,actor=self.user,category=category,name="Return queue product"),quantity=2,quantity_received=1)
        supplier_return=SupplierReturn.objects.create(organization=self.organization,purchase_order=approved_po,idempotency_key=uuid4(),request_fingerprint="a"*64,reason="Return queue",created_by=self.user)
        SupplierReturnLine.objects.create(supplier_return=supplier_return,purchase_order_line=returned_line,quantity=1)
        DispatchRequest.objects.create(organization=self.organization,idempotency_key=uuid4(),
            fingerprint="f"*64,customer_name_snapshot="Snapshot Customer")
        foreign=Organization.objects.create(name="Other queue tenant")
        foreign_user=User.objects.create_user(username="other-queue-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_customer=Party.objects.create(organization=foreign,kind=Party.Kind.CUSTOMER,name="Private Queue Customer")
        Quote.objects.create(organization=foreign,customer=foreign_customer,created_by=foreign_user)

        before=ReorderAlert.objects.count()
        response=self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code,200)
        self.assertEqual(ReorderAlert.objects.count(),before)
        self.assertContains(response,"Complete customer quotation")
        self.assertContains(response,f"Quote #{quote.pk}")
        self.assertContains(response,"Review purchase order")
        self.assertContains(response,"Confirm supplier return dispatch")
        self.assertContains(response,f"Order #{order.pk}")
        self.assertContains(response,f"Stocktake #{stocktake.pk}")
        self.assertContains(response,"Snapshot Customer")
        self.assertTrue(any("Customer order dispatched" == task["title"] for task in response.context["completed_tasks"]))
        self.assertNotContains(response,"Private Queue Customer")
        self.assertEqual(len(response.context["todo_tasks"]),7)
        self.assertTrue(any(task["title"]=="Follow up on quotation" and f"Quote #{sent_quote.pk}" in task["details"] for task in response.context["todo_tasks"]))
        self.assertTrue(any(task["title"]=="Check overdue supplier delivery" and f"PO #{approved_po.pk}" in task["details"] for task in response.context["todo_tasks"]))
        self.assertContains(response,"Supplier delivery outstanding")
        self.assertContains(response,"Customer response outstanding")
        self.assertTrue(any(f"Quote #{sent_quote.pk}" in task["details"] for task in response.context["waiting_tasks"]))


class WorkspaceSearchTests(TestCase):
    def setUp(self):
        from catalog.models import Category
        self.user=User.objects.create_user(username="workspace-search-owner",password="test-pass-12345")
        self.organization=Organization.objects.create(name="Workspace search tenant")
        Membership.objects.create(user=self.user,organization=self.organization,role=Membership.Role.OWNER)
        self.category=Category.objects.create(organization=self.organization,name="Parts",code_prefix="SEA")
        self.client.force_login(self.user)

    def test_global_search_finds_real_records_and_keeps_other_tenants_out(self):
        from catalog.models import Category, StockLocation
        from catalog.services import create_product
        from commerce.models import Party, PurchaseOrder, Quote, SalesOrder, SalesEnquiry, SalesReturn, SupplierReturn
        product=create_product(organization=self.organization,actor=self.user,category=self.category,
            name="Air filter",existing_code="AIR-100")
        customer=Party.objects.create(organization=self.organization,kind=Party.Kind.CUSTOMER,name="Apex Auto")
        supplier=Party.objects.create(organization=self.organization,kind=Party.Kind.SUPPLIER,name="Metro Parts")
        location=StockLocation.objects.create(organization=self.organization,name="Main",code="MAIN")
        order=SalesOrder.objects.create(organization=self.organization,customer=customer,location=location,created_by=self.user)
        purchase=PurchaseOrder.objects.create(organization=self.organization,supplier=supplier,location=location,created_by=self.user)
        Quote.objects.create(organization=self.organization,customer=customer,created_by=self.user)
        enquiry=SalesEnquiry.objects.create(organization=self.organization,customer=customer,contact_name="Apex contact",
            subject="Private subject",details="PRIVATE-ENQUIRY-DETAIL: exact confidential customer request",created_by=self.user)
        sales_return=SalesReturn.objects.create(organization=self.organization,order=order,idempotency_key=uuid.uuid4(),
            request_fingerprint="a"*64,reason="PRIVATE-SALES-RETURN-REASON",created_by=self.user)
        supplier_return=SupplierReturn.objects.create(organization=self.organization,purchase_order=purchase,idempotency_key=uuid.uuid4(),
            request_fingerprint="b"*64,reason="PRIVATE-SUPPLIER-RETURN-REASON",created_by=self.user)
        foreign=Organization.objects.create(name="Foreign search tenant")
        foreign_user=User.objects.create_user(username="foreign-search-owner",password="test-pass-12345")
        Membership.objects.create(user=foreign_user,organization=foreign,role=Membership.Role.OWNER)
        foreign_category=Category.objects.create(
            organization=foreign,name="Other parts",code_prefix="OTH")
        foreign_product=create_product(organization=foreign,actor=foreign_user,category=foreign_category,
            name="Private Air filter",existing_code="AIR-999")
        foreign_customer=Party.objects.create(organization=foreign,kind=Party.Kind.CUSTOMER,name="Apex Auto Foreign")
        foreign_location=StockLocation.objects.create(organization=foreign,name="Other",code="OTHR")
        SalesOrder.objects.create(organization=foreign,customer=foreign_customer,location=foreign_location,created_by=foreign_user)
        foreign_enquiry=SalesEnquiry.objects.create(organization=foreign,contact_name="Apex Auto Foreign contact",
            subject="Foreign private subject",details="Foreign private details",created_by=foreign_user)
        foreign_order=SalesOrder.objects.create(organization=foreign,customer=foreign_customer,location=foreign_location,created_by=foreign_user)
        SalesReturn.objects.create(organization=foreign,order=foreign_order,idempotency_key=uuid.uuid4(),
            request_fingerprint="c"*64,reason="Foreign return",created_by=foreign_user)
        foreign_purchase=PurchaseOrder.objects.create(organization=foreign,supplier=Party.objects.create(
            organization=foreign,kind=Party.Kind.SUPPLIER,name="Metro Parts Foreign"),location=foreign_location,created_by=foreign_user)
        SupplierReturn.objects.create(organization=foreign,purchase_order=foreign_purchase,idempotency_key=uuid.uuid4(),
            request_fingerprint="d"*64,reason="Foreign supplier return",created_by=foreign_user)

        product_response=self.client.post(reverse("workspace_search"),{"q":"AIR-100"})
        self.assertContains(product_response,"Air filter")
        self.assertNotContains(product_response,"Private Air filter")
        customer_response=self.client.post(reverse("workspace_search"),{"q":"Apex Auto"})
        self.assertContains(customer_response,"Apex Auto")
        self.assertContains(customer_response,f"Order #{order.pk}")
        self.assertContains(customer_response,"Quote #")
        self.assertContains(customer_response,f"Enquiry #{enquiry.pk}")
        self.assertContains(customer_response,f"Return #{sales_return.pk}")
        self.assertNotContains(customer_response,"Apex Auto Foreign")
        self.assertNotContains(customer_response,f"Enquiry #{foreign_enquiry.pk}")
        self.assertNotContains(customer_response,"Foreign private details")
        self.assertNotContains(customer_response,"PRIVATE-ENQUIRY-DETAIL")
        self.assertNotContains(customer_response,"PRIVATE-SALES-RETURN-REASON")
        self.assertNotContains(customer_response,"PRIVATE-SUPPLIER-RETURN-REASON")
        private_note_search=self.client.post(reverse("workspace_search"),{"q":"PRIVATE-ENQUIRY-DETAIL"})
        self.assertContains(private_note_search,"No enquiry matches.")
        self.assertNotContains(private_note_search,"exact confidential customer request")
        supplier_response=self.client.post(reverse("workspace_search"),{"q":"Metro Parts"})
        self.assertContains(supplier_response,"Metro Parts")
        self.assertContains(supplier_response,"PO #")
        self.assertContains(supplier_response,f"Return #{supplier_return.pk}")
        numeric_response=self.client.post(reverse("workspace_search"),{"q":str(order.pk)})
        self.assertContains(numeric_response,f"Order #{order.pk}")
        numeric_enquiry=self.client.post(reverse("workspace_search"),{"q":str(enquiry.pk)})
        self.assertContains(numeric_enquiry,f"Enquiry #{enquiry.pk}")
        numeric_sales_return=self.client.post(reverse("workspace_search"),{"q":str(sales_return.pk)})
        self.assertContains(numeric_sales_return,f"Return #{sales_return.pk}")
        numeric_supplier_return=self.client.post(reverse("workspace_search"),{"q":str(supplier_return.pk)})
        self.assertContains(numeric_supplier_return,f"Return #{supplier_return.pk}")
        self.assertEqual(customer_response["Cache-Control"],"private, no-store")
        get_with_query=self.client.get(reverse("workspace_search"),{"q":"Apex Auto"})
        self.assertNotContains(get_with_query,"Apex Auto")
        self.assertContains(get_with_query,"Search across this workspace")
        self.assertNotContains(customer_response,'?q=')

    def test_workspace_search_caps_enquiry_matches_per_section(self):
        from commerce.models import SalesEnquiry
        for index in range(9):
            SalesEnquiry.objects.create(organization=self.organization,contact_name="Cap Search Contact",
                subject=f"Private subject {index}",details=f"Private details {index}",created_by=self.user)
        response=self.client.post(reverse("workspace_search"),{"q":"Cap Search Contact"})
        self.assertEqual(response.content.decode().count(">Enquiry #"),8)

    def test_workspace_switch_uses_explicit_labeled_submit(self):
        second=Organization.objects.create(name="Second workspace")
        Membership.objects.create(user=self.user,organization=second,role=Membership.Role.OWNER)
        response=self.client.get(reverse("dashboard"))
        self.assertContains(response,'id="workspace-organization"')
        self.assertContains(response,'>Switch</button>')
        self.assertNotContains(response,'onchange="this.form.submit()"')
        switched=self.client.post(reverse("organization_switch"),{"organization_id":second.pk})
        self.assertRedirects(switched,reverse("dashboard"))
        self.assertEqual(self.client.session["organization_id"],second.pk)

class PasswordChangeTests(TestCase):
    def setUp(self):
        self.password="A-Strong-Example-Passphrase-443!"
        self.user=User.objects.create_user(username="secure-user",password=self.password)

    def test_password_change_requires_current_password_and_preserves_session(self):
        response=self.client.get(reverse("password_change"))
        self.assertRedirects(response,f"{reverse('login')}?next={reverse('password_change')}")
        self.client.force_login(self.user)
        response=self.client.post(reverse("password_change"),{
            "old_password":"incorrect","new_password1":"Another-Strong-Example-Passphrase-779!",
            "new_password2":"Another-Strong-Example-Passphrase-779!",
        })
        self.assertEqual(response.status_code,200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.password))
        new_password="Another-Strong-Example-Passphrase-779!"
        response=self.client.post(reverse("password_change"),{
            "old_password":self.password,"new_password1":new_password,"new_password2":new_password,
        })
        self.assertRedirects(response,reverse("password_change_done"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new_password))
        self.assertEqual(self.client.get(reverse("password_change_done")).status_code,200)

class MemberManagementTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_user(username="owner@example.test",email="owner@example.test",password="test-pass-12345")
        self.org=Organization.objects.create(name="Workspace")
        Membership.objects.create(organization=self.org,user=self.owner,role=Membership.Role.OWNER)
        self.user=User.objects.create_user(username="staff@example.test",email="staff@example.test",password="test-pass-12345")
        self.client.force_login(self.owner)

    def test_owner_member_export_is_tenant_scoped_formula_safe_and_excludes_secrets(self):
        import csv,io
        self.user.first_name="=2+2"; self.user.save(update_fields=("first_name",))
        Membership.objects.create(organization=self.org,user=self.user,role=Membership.Role.STAFF)
        invitation=OrganizationInvitation.objects.create(organization=self.org,email="pending@example.test",
            role=Membership.Role.MANAGER,token_hash=hashlib.sha256(b"private-token").hexdigest(),
            invited_by=self.owner,expires_at=timezone.now()+timedelta(days=7))
        other=Organization.objects.create(name="Private organization")
        private=User.objects.create_user(username="private-member@example.test",email="private-member@example.test")
        Membership.objects.create(organization=other,user=private,role=Membership.Role.OWNER)
        self.assertContains(self.client.get(reverse("member_list")),reverse("member_data_export"))
        response=self.client.get(reverse("member_data_export"))
        self.assertTrue(response.streaming)
        self.assertEqual(response["Cache-Control"],"private, no-store")
        content=b"".join(response.streaming_content).decode("utf-8")
        rows=list(csv.DictReader(io.StringIO(content)))
        self.assertEqual(len(rows),3)
        self.assertEqual({row["record_type"] for row in rows},{"membership","invitation"})
        self.assertIn("'=2+2",content)
        self.assertIn("pending@example.test",content)
        self.assertNotIn("private-member@example.test",content)
        self.assertNotIn(invitation.token_hash,content)
        self.assertNotIn("private-token",content)

    def test_staff_cannot_export_organization_member_access(self):
        Membership.objects.filter(organization=self.org,user=self.owner).update(role=Membership.Role.STAFF)
        response=self.client.get(reverse("member_data_export"))
        self.assertRedirects(response,reverse("dashboard"))

    def test_owner_adds_existing_member_and_can_change_role(self):
        self.assertEqual(self.client.get(reverse("member_list")).status_code,200)
        response=self.client.post(reverse("member_list"),{"existing-email":self.user.email,"existing-role":Membership.Role.STAFF})
        self.assertRedirects(response,reverse("member_list"))
        member=Membership.objects.get(organization=self.org,user=self.user)
        self.assertEqual(member.role,Membership.Role.STAFF)
        self.client.post(reverse("member_update",args=[member.pk]),{"role":Membership.Role.ADMIN,"action":"save"})
        member.refresh_from_db(); self.assertEqual(member.role,Membership.Role.ADMIN)
        self.client.post(reverse("member_update",args=[member.pk]),{"role":Membership.Role.MANAGER,"action":"unexpected"})
        member.refresh_from_db(); self.assertEqual(member.role,Membership.Role.ADMIN)

    def test_owner_add_existing_member_path_obeys_configured_limit(self):
        from billing.models import BillingPlan, OrganizationSubscription
        plan=BillingPlan.objects.create(code="member-add-limit-test",name="Member add limit test",module_codes=[],
            feature_limits={"members":1},period_days=30)
        OrganizationSubscription.objects.create(organization=self.org,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        response=self.client.post(reverse("member_list"),{
            "existing-email":self.user.email,"existing-role":Membership.Role.STAFF})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"configured limit of 1 active member")
        self.assertFalse(Membership.objects.filter(organization=self.org,user=self.user).exists())

    def test_owner_cannot_reactivate_existing_member_over_configured_limit(self):
        from billing.models import BillingPlan, OrganizationSubscription
        target=Membership.objects.create(organization=self.org,user=self.user,role=Membership.Role.STAFF,is_active=False)
        plan=BillingPlan.objects.create(code="member-reactivate-limit-test",name="Member reactivate limit test",module_codes=[],
            feature_limits={"members":1},period_days=30)
        OrganizationSubscription.objects.create(organization=self.org,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        response=self.client.post(reverse("member_update",args=[target.pk]),{
            "role":Membership.Role.STAFF,"action":"reactivate"},follow=True)
        self.assertContains(response,"configured limit of 1 active member")
        target.refresh_from_db()
        self.assertFalse(target.is_active)

    def test_owner_cannot_be_deactivated_through_member_management(self):
        response=self.client.post(reverse("member_update",args=[Membership.objects.get(user=self.owner).pk]),{"role":Membership.Role.STAFF,"action":"deactivate"})
        self.assertRedirects(response,reverse("member_list"))
        self.assertTrue(Membership.objects.get(user=self.owner).is_active)

    def test_administrator_cannot_grant_administrator_role(self):
        Membership.objects.filter(organization=self.org,user=self.owner).update(role=Membership.Role.ADMIN)
        target=Membership.objects.create(organization=self.org,user=self.user,role=Membership.Role.STAFF)
        self.client.post(reverse("member_update",args=[target.pk]),{"role":Membership.Role.ADMIN,"action":"save"})
        target.refresh_from_db(); self.assertEqual(target.role,Membership.Role.STAFF)

    def test_manager_cannot_view_member_management_and_unknown_email_is_not_added(self):
        Membership.objects.filter(organization=self.org,user=self.owner).update(role=Membership.Role.MANAGER)
        self.assertRedirects(self.client.get(reverse("member_list")),reverse("dashboard"))
        Membership.objects.filter(organization=self.org,user=self.owner).update(role=Membership.Role.OWNER)
        response=self.client.post(reverse("member_list"),{"existing-email":"missing@example.test","existing-role":Membership.Role.STAFF})
        self.assertEqual(response.status_code,200)
        self.assertFalse(Membership.objects.filter(organization=self.org,user__email="missing@example.test").exists())

class LoginThrottleTests(TestCase):
    def test_failed_login_attempts_are_hashed_and_throttled(self):
        for _ in range(15):
            response=self.client.post(reverse("login"),{"email":"guess@example.test","password":"incorrect"})
            self.assertEqual(response.status_code,200)
        row=LoginAttempt.objects.first()
        self.assertNotEqual(row.identifier_hash,"guess@example.test")
        blocked=self.client.post(reverse("login"),{"email":"guess@example.test","password":"incorrect"})
        self.assertEqual(blocked.status_code,429)
        self.assertEqual(blocked["Retry-After"],"900")

    def test_successful_login_remains_available_before_limit(self):
        User.objects.create_user(username="ok@example.test",email="ok@example.test",password="Secure-Testing-Password-881!")
        response=self.client.post(reverse("login"),{"email":"ok@example.test","password":"Secure-Testing-Password-881!"})
        self.assertEqual(response.status_code,302)

    def test_login_next_accepts_local_paths_and_rejects_external_hosts(self):
        User.objects.create_user(username="next@example.test",email="next@example.test",password="Secure-Testing-Password-881!")
        local=self.client.post(reverse("login"),{"email":"next@example.test","password":"Secure-Testing-Password-881!","next":"/commerce/quotes/"})
        self.assertEqual(local["Location"],"/commerce/quotes/")
        self.client.logout()
        external=self.client.post(reverse("login"),{"email":"next@example.test","password":"Secure-Testing-Password-881!","next":"https://evil.example/"})
        self.assertEqual(external["Location"],reverse("dashboard"))

class InvitationTests(TestCase):
    def setUp(self):
        self.owner=User.objects.create_user(username="owner@invite.test",email="owner@invite.test",password="test-pass-12345")
        self.organization=Organization.objects.create(name="Invite Workspace")
        Membership.objects.create(organization=self.organization,user=self.owner,role=Membership.Role.OWNER)
        self.client.force_login(self.owner)

    def make_invite(self,email="new@invite.test"):
        response=self.client.post(reverse("member_list"),{"action":"invite","invite-email":email,"invite-role":Membership.Role.STAFF})
        self.assertEqual(response.status_code,302)
        invitation=OrganizationInvitation.objects.filter(organization=self.organization,email=email).order_by("-created_at").first()
        return invitation,self.client.session["new_invitation_url"]

    def test_invitation_creates_account_and_membership_once(self):
        invitation,url=self.make_invite()
        path=urlparse(url).path
        token=path.strip("/").split("/")[-1]
        self.assertEqual(invitation.token_hash,hashlib.sha256(token.encode()).hexdigest())
        invitee=Client()
        with override_settings(DEBUG=True):
            page=invitee.get(path)
            self.assertEqual(page.status_code,200)
            self.assertEqual(page["Referrer-Policy"],"no-referrer")
            self.assertEqual(page["Cache-Control"],"no-store")
            response=invitee.post(path,{"name":"New User","password":"Good-New-Member-Passphrase-555!"})
        self.assertEqual(response.status_code,302)
        user=User.objects.get(email=invitation.email)
        member=Membership.objects.get(organization=self.organization,user=user)
        self.assertEqual(member.role,Membership.Role.STAFF)
        invitation.refresh_from_db(); self.assertIsNotNone(invitation.accepted_at)
        self.assertEqual(invitee.get(path).status_code,404)

    def test_configured_member_limit_rejects_invitation_without_creating_account_or_membership(self):
        from billing.models import BillingPlan, OrganizationSubscription
        invitation,url=self.make_invite("limited@invite.test")
        plan=BillingPlan.objects.create(code="member-limit-test",name="Member limit test",module_codes=[],
            feature_limits={"members":1},period_days=30)
        OrganizationSubscription.objects.create(organization=self.organization,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        with override_settings(DEBUG=True):
            response=Client().post(urlparse(url).path,{
                "name":"Over limit","password":"Good-New-Member-Passphrase-555!"})
        self.assertEqual(response.status_code,200)
        self.assertContains(response,"configured limit of 1 active member")
        self.assertFalse(User.objects.filter(email=invitation.email).exists())
        self.assertFalse(Membership.objects.filter(organization=self.organization,user__email=invitation.email).exists())
        invitation.refresh_from_db()
        self.assertIsNone(invitation.accepted_at)

    def test_existing_user_must_sign_in_to_the_matching_account(self):
        user=User.objects.create_user(username="existing@invite.test",email="existing@invite.test",password="Existing-Passphrase-999!")
        _,url=self.make_invite(user.email); path=urlparse(url).path
        other=Client(); other.force_login(self.owner)
        self.assertEqual(other.post(path,{}).status_code,200)
        invitee=Client(); invitee.force_login(user)
        with override_settings(DEBUG=False):
            self.assertEqual(invitee.get(path).status_code,200)
            self.assertEqual(invitee.post(path,{}).status_code,302)
        self.assertTrue(Membership.objects.filter(organization=self.organization,user=user,is_active=True).exists())

    def test_production_invites_require_preexisting_account(self):
        with override_settings(DEBUG=True):
            invitation,url=self.make_invite("unverified@invite.test")
        invitee=Client()
        with override_settings(DEBUG=False):
            response=invitee.post(urlparse(url).path,{"name":"No Verify","password":"Good-New-Member-Passphrase-555!"})
        self.assertEqual(response.status_code,503)
        self.assertFalse(User.objects.filter(email=invitation.email).exists())

    def test_duplicate_matching_accounts_are_rejected_as_ambiguous(self):
        User.objects.create_user(username="dup-one",email="dup@invite.test",password="one-pass")
        User.objects.create_user(username="dup-two",email="dup@invite.test",password="two-pass")
        with self.assertRaises(InvitationError):
            create_invitation(organization=self.organization,actor=self.owner,email="dup@invite.test",role=Membership.Role.STAFF)

    def test_invitation_can_be_revoked_or_expires(self):
        invitation,url=self.make_invite("revoked@invite.test")
        self.client.post(reverse("invitation_revoke",args=[invitation.pk]))
        self.assertEqual(Client().get(urlparse(url).path).status_code,404)
        replaced,_=self.make_invite("revoked@invite.test")
        invitation.refresh_from_db(); self.assertIsNotNone(invitation.revoked_at)
        self.assertNotEqual(replaced.pk,invitation.pk)
        invitation,url=self.make_invite("expired@invite.test")
        OrganizationInvitation.objects.filter(pk=invitation.pk).update(expires_at=timezone.now()-timedelta(minutes=1))
        self.assertEqual(Client().get(urlparse(url).path).status_code,404)


@skipUnlessDBFeature("has_select_for_update")
class InvitationUsageLimitConcurrencyTests(TransactionTestCase):
    reset_sequences=True

    def test_concurrent_acceptance_cannot_overshoot_member_limit(self):
        from billing.models import BillingPlan, OrganizationSubscription
        owner=User.objects.create_user(username="limit-owner@example.test",email="limit-owner@example.test",password="test-pass-12345")
        organization=Organization.objects.create(name="Member limit race")
        Membership.objects.create(organization=organization,user=owner,role=Membership.Role.OWNER)
        plan=BillingPlan.objects.create(code="member-limit-race",name="Member limit race",module_codes=[],
            feature_limits={"members":2},period_days=30)
        OrganizationSubscription.objects.create(organization=organization,plan=plan,
            status=OrganizationSubscription.Status.ACTIVE)
        tokens=("member-limit-race-token-one","member-limit-race-token-two")
        for index,token in enumerate(tokens,1):
            OrganizationInvitation.objects.create(organization=organization,email=f"limit-{index}@example.test",
                role=Membership.Role.STAFF,token_hash=hashlib.sha256(token.encode()).hexdigest(),invited_by=owner,
                expires_at=timezone.now()+timedelta(days=1))
        barrier=Barrier(2)

        def accept(token,index):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                try:
                    return ("accepted",accept_invitation(token=token,name=f"Invitee {index}",
                        password="Good-New-Member-Passphrase-555!")[0].pk)
                except InvitationError as error:
                    return ("blocked",str(error))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda args:accept(*args),zip(tokens,(1,2))))
        self.assertEqual(sorted(result[0] for result in results),["accepted","blocked"])
        self.assertEqual(Membership.objects.filter(organization=organization,is_active=True).count(),2)
        self.assertEqual(User.objects.filter(username__startswith="limit-",email__endswith="@example.test").exclude(pk=owner.pk).count(),1)
