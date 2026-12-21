from functools import wraps
from datetime import timedelta
import hashlib, secrets
from django.contrib import messages
from django.contrib.auth import password_validation
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db import IntegrityError
from django.db.models import Q
from django.shortcuts import redirect
from django.utils import timezone
from .models import Membership, Organization, OrganizationInvitation

WRITE_ROLES = {Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.MANAGER}
STOCK_ROLES = WRITE_ROLES | {Membership.Role.STAFF}

class InvitationError(Exception):
    pass

def invited_user_for_email(email):
    matches=list(User.objects.filter(Q(email__iexact=email)|Q(username__iexact=email)).distinct()[:2])
    if len(matches)>1:
        raise InvitationError("Multiple accounts match this email. Ask a system administrator to resolve the account records.")
    return matches[0] if matches else None

def invitation_by_token(token):
    digest=hashlib.sha256(token.encode()).hexdigest()
    invitation=OrganizationInvitation.objects.filter(token_hash=digest,accepted_at__isnull=True,revoked_at__isnull=True,expires_at__gt=timezone.now()).select_related("organization").first()
    if not invitation: raise InvitationError("This invitation is invalid, expired, or already used.")
    return invitation

@transaction.atomic
def create_invitation(*,organization,actor,email,role):
    actor_membership=Membership.objects.filter(organization=organization,user=actor,is_active=True,role__in=[Membership.Role.OWNER,Membership.Role.ADMIN]).first()
    if not actor_membership: raise InvitationError("Only an owner or administrator can invite members.")
    email=email.strip().lower()
    allowed={Membership.Role.MANAGER,Membership.Role.STAFF,Membership.Role.READ_ONLY}
    if actor_membership.role==Membership.Role.OWNER: allowed.add(Membership.Role.ADMIN)
    if role not in allowed: raise InvitationError("That member role cannot be invited by your account.")
    user=invited_user_for_email(email)
    if user and not user.is_active:
        raise InvitationError("This account is disabled. Ask a system administrator to reactivate it before inviting the user.")
    if user and Membership.objects.filter(organization=organization,user=user,is_active=True).exists():
        raise InvitationError("This account is already an active member.")
    now=timezone.now()
    OrganizationInvitation.objects.filter(organization=organization,email__iexact=email,accepted_at__isnull=True,revoked_at__isnull=True).update(revoked_at=now)
    token=secrets.token_urlsafe(32)
    try:
        with transaction.atomic():
            invitation=OrganizationInvitation.objects.create(organization=organization,email=email,role=role,token_hash=hashlib.sha256(token.encode()).hexdigest(),invited_by=actor,expires_at=now+timedelta(days=7))
    except IntegrityError as exc:
        raise InvitationError("An invitation was just created for this address. Refresh and try again if needed.") from exc
    return invitation,token

@transaction.atomic
def add_existing_member(*,organization,actor,user,role):
    """Add an existing account under tenant-scoped role and plan-limit checks."""
    actor_membership=Membership.objects.filter(organization=organization,user=actor,is_active=True,
        role__in=[Membership.Role.OWNER,Membership.Role.ADMIN]).first()
    if not actor_membership:
        raise InvitationError("Only an owner or administrator can add members.")
    allowed={Membership.Role.MANAGER,Membership.Role.STAFF,Membership.Role.READ_ONLY}
    if actor_membership.role==Membership.Role.OWNER:
        allowed.add(Membership.Role.ADMIN)
    if role not in allowed:
        raise InvitationError("That member role cannot be assigned by your account.")
    if not user.is_active:
        raise InvitationError("This account is disabled. Ask a system administrator to reactivate it.")
    if Membership.objects.filter(organization=organization,user=user).exists():
        raise InvitationError("This user already has a membership in this organization.")
    from billing.limits import UsageLimitExceeded, enforce_usage_limit
    try:
        enforce_usage_limit(organization=organization,resource="members")
    except UsageLimitExceeded as error:
        raise InvitationError(str(error)) from error
    try:
        return Membership.objects.create(organization=organization,user=user,role=role)
    except IntegrityError as error:
        raise InvitationError("This account was added by another request. Refresh the member list.") from error

@transaction.atomic
def reactivate_member(*,organization,actor,membership_id,role):
    """Reactivate a tenant member only when the configured member limit allows it."""
    Organization.objects.select_for_update().get(pk=organization.pk)
    actor_membership=Membership.objects.filter(organization=organization,user=actor,is_active=True,
        role__in=[Membership.Role.OWNER,Membership.Role.ADMIN]).first()
    if not actor_membership:
        raise InvitationError("Only an owner or administrator can manage members.")
    target=Membership.objects.select_for_update().filter(organization=organization,pk=membership_id).select_related("user").first()
    if target is None:
        raise InvitationError("This organization membership is unavailable.")
    if target.role==Membership.Role.OWNER or target.user_id==actor.pk:
        raise InvitationError("Owner and self access changes must be handled separately.")
    if actor_membership.role==Membership.Role.ADMIN and target.role==Membership.Role.ADMIN:
        raise InvitationError("Administrators cannot change another administrator.")
    allowed={Membership.Role.MANAGER,Membership.Role.STAFF,Membership.Role.READ_ONLY}
    if actor_membership.role==Membership.Role.OWNER:
        allowed.add(Membership.Role.ADMIN)
    if role not in allowed:
        raise InvitationError("That membership role is not allowed.")
    if not target.user.is_active:
        raise InvitationError("This account is disabled. Ask a system administrator to reactivate it.")
    from billing.limits import UsageLimitExceeded, enforce_usage_limit
    try:
        enforce_usage_limit(organization=organization,resource="members",exclude_member_user_id=target.user_id)
    except UsageLimitExceeded as error:
        raise InvitationError(str(error)) from error
    target.is_active=True
    target.role=role
    target.save(update_fields=("role","is_active"))
    return target

@transaction.atomic
def accept_invitation(*,token,name,password,actor=None):
    digest=hashlib.sha256(token.encode()).hexdigest()
    invitation=OrganizationInvitation.objects.select_for_update().filter(token_hash=digest,accepted_at__isnull=True,revoked_at__isnull=True,expires_at__gt=timezone.now()).first()
    if not invitation: raise InvitationError("This invitation is invalid, expired, or already used.")
    from billing.limits import UsageLimitExceeded, enforce_usage_limit
    existing=invited_user_for_email(invitation.email)
    if existing:
        if not existing.is_active: raise InvitationError("The invited account is disabled.")
        if actor is None or actor.pk!=existing.pk: raise InvitationError("Sign in to the invited account to accept this invitation.")
        user=existing
    else:
        if actor is not None: raise InvitationError("This invitation email does not match your signed-in account.")
        password_validation.validate_password(password)
        user=None
    membership=Membership.objects.filter(organization=invitation.organization,user=user).first() if user else None
    if membership and membership.is_active:
        raise InvitationError("This account is already a member of the organization.")
    try:
        enforce_usage_limit(organization=invitation.organization,resource="members",
            exclude_member_user_id=user.pk if membership else None)
    except UsageLimitExceeded as error:
        raise InvitationError(str(error)) from error
    if user is None:
        user=User.objects.create_user(username=invitation.email,email=invitation.email,first_name=name,password=password)
    if membership:
        membership.role=invitation.role; membership.is_active=True; membership.save(update_fields=("role","is_active"))
    else:
        Membership.objects.create(organization=invitation.organization,user=user,role=invitation.role)
    invitation.accepted_at=timezone.now(); invitation.save(update_fields=("accepted_at",))
    return user,invitation.organization

@transaction.atomic
def revoke_invitation(*,organization,actor,invitation_id):
    if not Membership.objects.filter(organization=organization,user=actor,is_active=True,role__in=[Membership.Role.OWNER,Membership.Role.ADMIN]).exists():
        raise InvitationError("Only an owner or administrator can revoke invitations.")
    invitation=OrganizationInvitation.objects.select_for_update().filter(pk=invitation_id,organization=organization,accepted_at__isnull=True,revoked_at__isnull=True).first()
    if not invitation: raise InvitationError("This invitation is already used, expired, or revoked.")
    invitation.revoked_at=timezone.now(); invitation.save(update_fields=("revoked_at",))
    return invitation

def active_membership(request):
    if not request.user.is_authenticated:
        return None
    qs = Membership.objects.select_related("organization").filter(user=request.user, is_active=True)
    organization_id = request.session.get("organization_id")
    if organization_id:
        member = qs.filter(organization_id=organization_id).first()
        if member:
            return member
        request.session.pop("organization_id", None)
    member = qs.first()
    if member:
        request.session["organization_id"] = member.organization_id
    return member

def membership_required(roles=None):
    allowed = set(roles) if roles is not None else None
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(request, *args, **kwargs):
            member = active_membership(request)
            if member is None:
                return redirect("organization_create")
            if allowed is not None and member.role not in allowed:
                messages.error(request, "Your role does not allow that action.")
                return redirect("dashboard")
            request.membership = member
            return view(request, *args, **kwargs)
        return wrapped
    return decorator
