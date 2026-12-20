from django.contrib.auth.models import User
import hashlib
from django.test import Client, TestCase, override_settings
from urllib.parse import urlparse
from datetime import timedelta
from django.utils import timezone
from django.urls import reverse
from .models import LoginAttempt, Membership, Organization, OrganizationInvitation
from .services import InvitationError, create_invitation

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
