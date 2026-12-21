from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.text import slugify
import uuid

class Organization(models.Model):
    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:160] or "organization"
            self.slug = f"{base}-{uuid.uuid4().hex[:8]}"
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

class Membership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Administrator"
        MANAGER = "manager", "Manager"
        STAFF = "staff", "Staff"
        READ_ONLY = "read_only", "Read only"

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="organization_memberships")
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.STAFF)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "user"), name="unique_org_membership")]

    def __str__(self):
        return f"{self.user} · {self.organization} ({self.role})"

class LoginAttempt(models.Model):
    class Kind(models.TextChoices):
        LOGIN = "login", "Login"
        PASSWORD_RESET = "password_reset", "Password reset"
    kind=models.CharField(max_length=16,choices=Kind.choices,default=Kind.LOGIN)
    identifier_hash=models.CharField(max_length=64)
    ip_hash=models.CharField(max_length=64)
    attempted_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        indexes=[
            models.Index(fields=("identifier_hash","attempted_at"),name="login_identifier_recent_idx"),
            models.Index(fields=("ip_hash","attempted_at"),name="login_ip_recent_idx"),
            models.Index(fields=("attempted_at",),name="login_attempt_recent_idx"),
        ]

class PasswordResetThrottle(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    window_started_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

class SignupVerification(models.Model):
    email = models.EmailField(max_length=150)
    first_name = models.CharField(max_length=160)
    organization_name = models.CharField(max_length=160)
    password_hash = models.CharField(max_length=256, blank=True)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        indexes = [models.Index(fields=("email", "expires_at"), name="signup_verify_email_exp_idx")]

class EmailChangeVerification(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="email_change_verifications")
    email = models.EmailField(max_length=150)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=("user", "expires_at"), name="email_change_user_exp_idx")]

class OrganizationInvitation(models.Model):
    organization=models.ForeignKey(Organization,on_delete=models.CASCADE,related_name="invitations")
    email=models.EmailField(max_length=150)
    role=models.CharField(max_length=16,choices=Membership.Role.choices)
    token_hash=models.CharField(max_length=64,unique=True)
    invited_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="organization_invitations")
    created_at=models.DateTimeField(auto_now_add=True)
    expires_at=models.DateTimeField()
    accepted_at=models.DateTimeField(null=True,blank=True)
    revoked_at=models.DateTimeField(null=True,blank=True)
    class Meta:
        indexes=[models.Index(fields=("organization","email","expires_at"),name="org_invite_email_expiry_idx")]
        constraints=[models.UniqueConstraint(fields=("organization","email"),condition=Q(accepted_at__isnull=True,revoked_at__isnull=True),name="unique_pending_org_invitation")]
