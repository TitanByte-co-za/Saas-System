from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.conf import settings
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.http import StreamingHttpResponse
from django.utils.text import get_valid_filename
import csv
from functools import wraps
from .forms import InvitationAcceptanceForm, MemberAddForm
from .models import Membership, OrganizationInvitation
from .services import (WRITE_ROLES, InvitationError, accept_invitation,
                       add_existing_member, create_invitation, invitation_by_token, invited_user_for_email, reactivate_member,
                       membership_required, revoke_invitation)

def _protect_invitation_response(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        response = view(*args, **kwargs)
        response["Referrer-Policy"] = "no-referrer"
        response["Cache-Control"] = "no-store"
        return response
    return wrapped

def _may_manage(request):
    return request.membership.role in (Membership.Role.OWNER, Membership.Role.ADMIN)

@membership_required(WRITE_ROLES)
@require_http_methods(["GET", "POST"])
def member_list(request):
    if not _may_manage(request):
        messages.error(request, "Only owners and administrators can manage members.")
        return redirect("dashboard")
    org=request.membership.organization
    form=MemberAddForm(actor_role=request.membership.role,prefix="existing")
    invitation_form=MemberAddForm(actor_role=request.membership.role,prefix="invite")
    if request.method=="POST" and request.POST.get("action")=="invite":
        invitation_form=MemberAddForm(request.POST,actor_role=request.membership.role,prefix="invite")
        if invitation_form.is_valid():
            try:
                _,token=create_invitation(organization=org,actor=request.user,email=invitation_form.cleaned_data["email"],role=invitation_form.cleaned_data["role"])
            except InvitationError as exc:
                invitation_form.add_error(None,str(exc))
            else:
                request.session["new_invitation_url"]=request.build_absolute_uri(reverse("invitation_accept",kwargs={"token":token}))
                messages.success(request,"Invitation created. Copy and share the link yourself; no email was sent.")
                return redirect("member_list")
    elif request.method=="POST":
        form=MemberAddForm(request.POST,actor_role=request.membership.role,prefix="existing")
        if form.is_valid():
            email=form.cleaned_data["email"]
            try: user=invited_user_for_email(email)
            except InvitationError as exc:
                form.add_error("email",str(exc))
            else:
                if not user:
                    form.add_error("email","No existing account uses this email. Create an invitation instead.")
                elif not user.is_active:
                    form.add_error("email","This account is disabled. Ask a system administrator to reactivate it.")
                elif Membership.objects.filter(organization=org,user=user).exists():
                    form.add_error("email","This user already has a membership in this organization.")
                else:
                    try:
                        add_existing_member(organization=org,actor=request.user,user=user,role=form.cleaned_data["role"])
                    except InvitationError as exc:
                        form.add_error(None,str(exc))
                    else:
                        messages.success(request,"Organization member added.")
                        return redirect("member_list")
    members=Membership.objects.filter(organization=org).select_related("user").order_by("created_at")
    pending=OrganizationInvitation.objects.filter(organization=org,accepted_at__isnull=True,revoked_at__isnull=True,expires_at__gt=timezone.now()).order_by("-created_at")
    invite_url=request.session.pop("new_invitation_url",None)
    return render(request,"accounts/member_list.html",{"members":members,"form":form,"invitation_form":invitation_form,"invite_url":invite_url,"pending_invitations":pending})

class _CsvEcho:
    def write(self,value): return value

def _member_csv_safe(value):
    text=str(value if value is not None else "")
    return "'"+text if text.lstrip().startswith(("=","+","-","@","\t","\r")) else text

@membership_required(WRITE_ROLES)
@require_GET
def member_data_export(request):
    """Export one organization's memberships and invite status without credentials/tokens."""
    if not _may_manage(request):
        return redirect("dashboard")
    organization=request.membership.organization
    memberships=Membership.objects.filter(organization=organization).select_related("user").order_by("pk").iterator(chunk_size=250)
    invitations=OrganizationInvitation.objects.filter(organization=organization).select_related("invited_by").order_by("pk").iterator(chunk_size=250)
    writer=csv.writer(_CsvEcho())
    def rows():
        yield writer.writerow(("record_type","username","email","first_name","last_name","role","is_active",
            "created_at","invited_by_username","invitation_status","expires_at","accepted_at","revoked_at"))
        for membership in memberships:
            user=membership.user
            values=("membership",user.username,user.email,user.first_name,user.last_name,membership.role,
                membership.is_active,membership.created_at.isoformat(),"","","","","")
            yield writer.writerow([_member_csv_safe(value) for value in values])
        now=timezone.now()
        for invitation in invitations:
            if invitation.accepted_at:
                status="accepted"
            elif invitation.revoked_at:
                status="revoked"
            elif invitation.expires_at<=now:
                status="expired"
            else:
                status="pending"
            values=("invitation","",invitation.email,"","",invitation.role,"",invitation.created_at.isoformat(),
                invitation.invited_by.username,status,invitation.expires_at.isoformat(),
                invitation.accepted_at.isoformat() if invitation.accepted_at else "",
                invitation.revoked_at.isoformat() if invitation.revoked_at else "")
            yield writer.writerow([_member_csv_safe(value) for value in values])
    response=StreamingHttpResponse(rows(),content_type="text/csv; charset=utf-8")
    response["Content-Disposition"]=f'attachment; filename="{get_valid_filename(organization.slug)}-memberships.csv"'
    response["X-Content-Type-Options"]="nosniff"
    response["Cache-Control"]="private, no-store"
    return response

@membership_required(WRITE_ROLES)
@require_POST
def invitation_revoke(request,invitation_id):
    if not _may_manage(request):
        messages.error(request,"Only owners and administrators can manage invitations.")
        return redirect("dashboard")
    try: revoke_invitation(organization=request.membership.organization,actor=request.user,invitation_id=invitation_id)
    except InvitationError as exc: messages.error(request,str(exc))
    else: messages.success(request,"Invitation revoked.")
    return redirect("member_list")

@_protect_invitation_response
@require_http_methods(["GET", "POST"])
def invitation_accept(request,token):
    try:
        invitation=invitation_by_token(token)
    except InvitationError:
        return render(request,"accounts/invitation_invalid.html",status=404)
    try: existing=invited_user_for_email(invitation.email)
    except InvitationError as exc:
        return render(request,"accounts/invitation_invalid.html",{"message":str(exc)},status=409)
    if existing is None and not settings.DEBUG:
        return render(request,"accounts/invitation_invalid.html",{"message":"New account creation requires verified email support, which is not configured. Ask your organization owner to provision the account first."},status=503)
    form=InvitationAcceptanceForm(request.POST if request.method=="POST" else None)
    error_message=None
    if existing and not existing.is_active:
        return render(request,"accounts/invitation_invalid.html",{"message":"This account is disabled. Contact the organization owner."},status=403)
    matching=bool(existing and request.user.is_authenticated and request.user.pk==existing.pk)
    if request.method=="POST":
        if existing and not matching:
            error_message="Sign in to the invited account, then reopen this invitation."
        elif request.user.is_authenticated and not existing:
            error_message="Sign out before creating the invited account."
        elif not existing and form.is_valid():
            try:
                user,organization=accept_invitation(token=token,name=form.cleaned_data["name"],password=form.cleaned_data["password"])
            except InvitationError as exc:
                form.add_error(None,str(exc))
            else:
                login(request,user); request.session["organization_id"]=organization.pk
                messages.success(request,"Your account is ready and you joined the organization.")
                return redirect("dashboard")
        elif existing and matching:
            try:
                user,organization=accept_invitation(token=token,name=existing.first_name or existing.username,password="",actor=existing)
            except InvitationError as exc:
                error_message=str(exc)
            else:
                login(request,user); request.session["organization_id"]=organization.pk
                messages.success(request,"You joined the organization.")
                return redirect("dashboard")
    return render(request,"accounts/invitation_accept.html",{"invitation":invitation,"form":form,"existing_account":bool(existing),"matching_user":matching,"error_message":error_message})

@membership_required(WRITE_ROLES)
@require_POST
def member_update(request,membership_id):
    if not _may_manage(request):
        messages.error(request,"Only owners and administrators can manage members.")
        return redirect("dashboard")
    current=request.membership
    target=get_object_or_404(Membership.objects.select_related("user"),pk=membership_id,organization=current.organization)
    if target.role==Membership.Role.OWNER or target.user_id==request.user.id:
        messages.error(request,"Owner and self access changes must be handled separately.")
        return redirect("member_list")
    if current.role==Membership.Role.ADMIN and target.role==Membership.Role.ADMIN:
        messages.error(request,"Administrators cannot change another administrator.")
        return redirect("member_list")
    allowed={Membership.Role.MANAGER,Membership.Role.STAFF,Membership.Role.READ_ONLY}
    if current.role==Membership.Role.OWNER: allowed.add(Membership.Role.ADMIN)
    role=request.POST.get("role")
    if role not in allowed:
        messages.error(request,"That membership role is not allowed.")
    else:
        action=request.POST.get("action")
        if action not in ("save","deactivate","reactivate"):
            messages.error(request,"Unknown member action.")
            return redirect("member_list")
        if action=="reactivate":
            try:
                reactivate_member(organization=current.organization,actor=request.user,
                    membership_id=target.pk,role=role)
            except InvitationError as exc:
                messages.error(request,str(exc))
            else:
                messages.success(request,"Member access updated.")
            return redirect("member_list")
        if action=="deactivate": target.is_active=False
        target.role=role
        target.save(update_fields=("role","is_active"))
        messages.success(request,"Member access updated.")
    return redirect("member_list")
