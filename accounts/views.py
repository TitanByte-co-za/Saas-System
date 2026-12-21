from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth import views as auth_views
from django.contrib.auth.hashers import make_password
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from django.views import View
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from datetime import timedelta
import hashlib, hmac, secrets, logging
from .forms import AccountPasswordResetForm, OrganizationForm, SignupForm, VerifiedSignupForm
from .models import EmailChangeVerification, LoginAttempt, Membership, Organization, PasswordResetThrottle, SignupVerification
from .services import membership_required

signup_logger=logging.getLogger("accounts.signup_verification")
email_change_logger=logging.getLogger("accounts.email_change")

def landing(request):
    return redirect("dashboard") if request.user.is_authenticated else redirect("login")

@never_cache
@require_http_methods(["GET", "POST"])
def signup(request):
    if not settings.PUBLIC_SIGNUP_ENABLED:
        raise Http404
    if request.user.is_authenticated:
        return redirect("dashboard")
    verified_signup = settings.PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED
    form_class = VerifiedSignupForm if verified_signup else SignupForm
    form = form_class(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        if verified_signup:
            _request_signup_verification(request, form.cleaned_data)
            return redirect("signup_verification_sent")
        try:
            with transaction.atomic():
                user = User.objects.create_user(username=email, email=email, first_name=form.cleaned_data["name"], password=form.cleaned_data["password"])
                organization = Organization.objects.create(name=form.cleaned_data["organization"])
                Membership.objects.create(organization=organization, user=user, role=Membership.Role.OWNER)
        except IntegrityError:
            form.add_error(None, "The account could not be created. Check the details and try again.")
        else:
            login(request, user)
            request.session["organization_id"] = organization.id
            return redirect("dashboard")
    response=render(request, "accounts/signup.html", {"form": form,
        "verification_required":verified_signup})
    if verified_signup:
        response["Referrer-Policy"]="no-referrer"
    return response

def _signup_token_digest(token):
    return hmac.new(settings.SECRET_KEY.encode("utf-8"),f"signup-verification:{token}".encode("utf-8"),hashlib.sha256).hexdigest()

def _request_signup_verification(request, cleaned_data):
    email=cleaned_data["email"].strip().lower()
    address=request.META.get("REMOTE_ADDR","unknown")[:80]
    email_hash=_login_digest("signup-email",email)
    ip_hash=_login_digest("signup-address",address)
    now=timezone.now()
    SignupVerification.objects.filter(expires_at__lt=now).delete()
    token=secrets.token_urlsafe(32)
    with transaction.atomic():
        throttled=_password_reset_throttled(email_hash=email_hash,ip_hash=ip_hash,now=now)
        # Duplicate-address outcomes stay indistinguishable from normal
        # verification requests; accounts are created only after link use.
        if throttled or User.objects.filter(Q(username__iexact=email)|Q(email__iexact=email)).exists():
            return
        verification=SignupVerification.objects.create(
            email=email,first_name=cleaned_data["name"],organization_name=cleaned_data["organization"],
            password_hash=make_password(cleaned_data["password"]),token_hash=_signup_token_digest(token),
            expires_at=now+timedelta(seconds=settings.SIGNUP_VERIFICATION_TIMEOUT),
        )
    context={"verification_url":request.build_absolute_uri(reverse("signup_verify",kwargs={"token":token})),
        "expires_in_hours":max(1,settings.SIGNUP_VERIFICATION_TIMEOUT//3600)}
    subject="".join(render_to_string("accounts/signup_verification_subject.txt",context).splitlines())
    body=render_to_string("accounts/signup_verification_email.txt",context)
    try:
        sent=EmailMultiAlternatives(subject,body,settings.DEFAULT_FROM_EMAIL,[email]).send()
        if sent != 1:
            raise RuntimeError("Signup verification message was not accepted by the configured backend.")
    except Exception as error:
        signup_logger.error("Signup verification email dispatch failed (%s)",type(error).__name__)
        SignupVerification.objects.filter(pk=verification.pk).delete()

@method_decorator(never_cache,name="dispatch")
class SignupVerificationConfirmView(View):
    def dispatch(self,request,*args,**kwargs):
        if not settings.PUBLIC_SIGNUP_ENABLED or not settings.PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED:
            response=render(request,"accounts/signup_verification_unavailable.html",status=503)
        else:
            response=super().dispatch(request,*args,**kwargs)
        response["Cache-Control"]="private, no-store"
        response["Referrer-Policy"]="no-referrer"
        return response

    def _get_pending(self,token):
        return SignupVerification.objects.filter(token_hash=_signup_token_digest(token),
            consumed_at__isnull=True,expires_at__gt=timezone.now()).first()

    def get(self,request,token):
        pending=self._get_pending(token)
        response=render(request,"accounts/signup_verification_confirm.html",{
            "valid_verification":pending is not None,
            "organization_name":pending.organization_name if pending else "",
        },status=200 if pending else 400)
        response["Cache-Control"]="no-store"
        return response

    def post(self,request,token):
        digest=_signup_token_digest(token)
        try:
            with transaction.atomic():
                pending=SignupVerification.objects.select_for_update().filter(
                    token_hash=digest,consumed_at__isnull=True,expires_at__gt=timezone.now()).first()
                if pending is None:
                    return render(request,"accounts/signup_verification_confirm.html",{"valid_verification":False},status=400)
                if User.objects.filter(Q(username__iexact=pending.email)|Q(email__iexact=pending.email)).exists():
                    pending.delete()
                    return render(request,"accounts/signup_verification_confirm.html",{"valid_verification":False},status=400)
                user=User(username=pending.email,email=pending.email,first_name=pending.first_name,password=pending.password_hash)
                user.save(force_insert=True)
                organization=Organization.objects.create(name=pending.organization_name)
                Membership.objects.create(organization=organization,user=user,role=Membership.Role.OWNER)
                pending.delete()
        except IntegrityError:
            # If another verified token for this address won the race, remove
            # this token's pending password hash instead of retaining it until
            # expiry. Leave it alone for unrelated database failures.
            pending_email=SignupVerification.objects.filter(token_hash=digest).values_list("email",flat=True).first()
            if pending_email and User.objects.filter(
                Q(username__iexact=pending_email)|Q(email__iexact=pending_email),
            ).exists():
                SignupVerification.objects.filter(token_hash=digest).delete()
            return render(request,"accounts/signup_verification_confirm.html",{"valid_verification":False},status=400)
        login(request,user)
        request.session["organization_id"]=organization.pk
        return redirect("dashboard")

@never_cache
def signup_verification_sent(request):
    response=render(request,"accounts/signup_verification_sent.html")
    response["Referrer-Policy"]="no-referrer"
    return response

@require_http_methods(["GET", "POST"])
def login_view(request):
    from django.contrib.auth import authenticate
    error = None
    if request.method == "POST":
        identifier=request.POST.get("email", "").strip().lower()[:254]
        address=request.META.get("REMOTE_ADDR", "unknown")[:80]
        identifier_hash=_login_digest("identifier",identifier)
        ip_hash=_login_digest("address",address)
        now=timezone.now()
        LoginAttempt.objects.filter(attempted_at__lt=now-timedelta(days=1)).delete()
        cutoff=now-timedelta(minutes=15)
        recent_logins=LoginAttempt.objects.filter(kind=LoginAttempt.Kind.LOGIN,attempted_at__gte=cutoff)
        identifier_failures=recent_logins.filter(identifier_hash=identifier_hash).count()
        address_failures=recent_logins.filter(ip_hash=ip_hash).count()
        if identifier_failures>=15 or address_failures>=100:
            response=render(request,"accounts/login.html",{"error":"Too many unsuccessful sign-in attempts. Try again in 15 minutes."},status=429)
            response["Retry-After"]="900"
            return response
        user = authenticate(request, username=identifier, password=request.POST.get("password", ""))
        if user is not None:
            login(request, user)
            next_url=request.POST.get("next") or request.GET.get("next")
            if next_url and url_has_allowed_host_and_scheme(next_url,allowed_hosts={request.get_host()},require_https=request.is_secure()):
                return redirect(next_url)
            return redirect("dashboard")
        LoginAttempt.objects.create(kind=LoginAttempt.Kind.LOGIN,identifier_hash=identifier_hash,ip_hash=ip_hash)
        error = "Email or password was not recognized."
    return render(request, "accounts/login.html", {"error": error})


def _email_change_digest(token):
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), f"account-email-change:{token}".encode("utf-8"), hashlib.sha256).hexdigest()


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def account_email_change(request):
    if not settings.ACCOUNT_EMAIL_CHANGE_ENABLED:
        return render(request, "accounts/email_change_disabled.html", status=503)
    error = None
    if request.method == "POST":
        email = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")
        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError
        try:
            validate_email(email)
            valid_email = len(email) <= 150
        except ValidationError:
            valid_email = False
        if not valid_email:
            error = "Enter a valid email address (up to 150 characters)."
        elif not request.user.check_password(password):
            error = "The current password was not recognized."
        elif email == request.user.email.strip().lower():
            error = "Enter an email address different from your current one."
        elif User.objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exclude(pk=request.user.pk).exists():
            error = "That email address is already used by an account."
        else:
            now = timezone.now()
            email_hash = _login_digest("email-change-target", email)
            ip_hash = _login_digest("email-change-address", request.META.get("REMOTE_ADDR", "unknown")[:80])
            if _password_reset_throttled(email_hash=email_hash, ip_hash=ip_hash, now=now):
                error = "Too many email-change requests. Try again later."
            else:
                raw_token = secrets.token_urlsafe(32)
                with transaction.atomic():
                    # Serialize pending-link replacement by locking the account row.
                    # Without this lock concurrent requests could each leave a valid
                    # token and later confirmations could overwrite each other.
                    locked_user = User.objects.select_for_update().get(pk=request.user.pk)
                    if not locked_user.check_password(password):
                        error = "The current password was not recognized."
                    elif User.objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exclude(pk=locked_user.pk).exists():
                        error = "That email address is already used by an account."
                    else:
                        EmailChangeVerification.objects.filter(user=locked_user, consumed_at__isnull=True).delete()
                        verification = EmailChangeVerification.objects.create(
                            user=locked_user, email=email, token_hash=_email_change_digest(raw_token),
                            expires_at=now + timedelta(minutes=30),
                        )
                if error:
                    verification = None
                else:
                    request.user = locked_user
                if verification is None:
                    response = render(request, "accounts/email_change_form.html", {"error": error, "current_email": request.user.email})
                    response["Cache-Control"] = "no-store"
                    response["Referrer-Policy"] = "no-referrer"
                    return response
                url = request.build_absolute_uri(reverse("account_email_change_confirm", kwargs={"token": raw_token}))
                body = render_to_string("accounts/email_change_email.txt", {"user": request.user, "url": url})
                try:
                    sent = EmailMultiAlternatives("Confirm your TitanByte account email change", body, settings.DEFAULT_FROM_EMAIL, [email]).send()
                except Exception as exc:
                    sent = 0
                    email_change_logger.error("Account email-change delivery failed (%s)", type(exc).__name__)
                if sent != 1:
                    verification.delete()
                    error = "The verification email could not be sent. Try again later."
                else:
                    response = redirect("account_email_change_sent")
                    response["Cache-Control"] = "no-store"
                    response["Referrer-Policy"] = "no-referrer"
                    return response
    response = render(request, "accounts/email_change_form.html", {"error": error, "current_email": request.user.email})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


@login_required
@never_cache
def account_email_change_sent(request):
    response = render(request, "accounts/email_change_sent.html")
    response["Referrer-Policy"] = "no-referrer"
    return response


@never_cache
@require_http_methods(["GET", "POST"])
def account_email_change_confirm(request, token):
    if not settings.ACCOUNT_EMAIL_CHANGE_ENABLED:
        return render(request, "accounts/email_change_disabled.html", status=503)
    digest = _email_change_digest(token)
    verification = EmailChangeVerification.objects.select_related("user").filter(
        token_hash=digest, consumed_at__isnull=True, expires_at__gt=timezone.now(),
    ).first()
    if verification is None:
        return render(request, "accounts/email_change_invalid.html", status=400)
    response = render(request, "accounts/email_change_confirm.html", {"verification": verification})
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    if request.method == "POST":
        try:
            with transaction.atomic():
                verification = EmailChangeVerification.objects.select_for_update().select_related("user").filter(
                    pk=verification.pk, consumed_at__isnull=True, expires_at__gt=timezone.now(),
                ).first()
                if verification is None:
                    return render(request, "accounts/email_change_invalid.html", status=400)
                user = User.objects.select_for_update().get(pk=verification.user_id)
                if User.objects.filter(Q(username__iexact=verification.email) | Q(email__iexact=verification.email)).exclude(pk=user.pk).exists():
                    return render(request, "accounts/email_change_invalid.html", {"conflict": True}, status=409)
                user.username = verification.email
                user.email = verification.email
                user.save(update_fields=["username", "email"])
                verification.consumed_at = timezone.now()
                verification.save(update_fields=["consumed_at"])
                EmailChangeVerification.objects.filter(user=user, consumed_at__isnull=True).exclude(pk=verification.pk).delete()
        except IntegrityError:
            return render(request, "accounts/email_change_invalid.html", {"conflict": True}, status=409)
        response = redirect("account_email_change_done")
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response
    return response


@login_required
@never_cache
def account_email_change_done(request):
    response = render(request, "accounts/email_change_done.html")
    response["Referrer-Policy"] = "no-referrer"
    return response

def _login_digest(kind,value):
    key=settings.SECRET_KEY.encode("utf-8")
    return hmac.new(key,f"login:{kind}:{value}".encode("utf-8"),hashlib.sha256).hexdigest()

class PasswordResetPrivacyHeadersMixin:
    """Keep bearer reset tokens out of referrer headers if page assets change."""
    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response["Referrer-Policy"] = "no-referrer"
        return response

@method_decorator(never_cache, name="dispatch")
class AccountPasswordResetView(PasswordResetPrivacyHeadersMixin, auth_views.PasswordResetView):
    form_class = AccountPasswordResetForm
    template_name = "accounts/password_reset_form.html"
    email_template_name = "accounts/password_reset_email.txt"
    subject_template_name = "accounts/password_reset_subject.txt"
    success_url = reverse_lazy("password_reset_done")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["recovery_enabled"] = settings.ACCOUNT_RECOVERY_EMAIL_ENABLED
        return context

    def form_valid(self, form):
        if not settings.ACCOUNT_RECOVERY_EMAIL_ENABLED:
            return render(self.request, "accounts/password_reset_disabled.html", status=503)
        email = form.cleaned_data["email"].strip().lower()
        address = self.request.META.get("REMOTE_ADDR", "unknown")[:80]
        email_hash = _login_digest("reset-email", email)
        ip_hash = _login_digest("reset-address", address)
        now = timezone.now()
        if _password_reset_throttled(email_hash=email_hash, ip_hash=ip_hash, now=now):
            # Match the ordinary completed form response; rate limiting must
            # not reveal whether this email belongs to an account.
            return redirect(self.success_url)
        return super().form_valid(form)


@method_decorator(never_cache, name="dispatch")
class AccountPasswordResetDoneView(PasswordResetPrivacyHeadersMixin, auth_views.PasswordResetDoneView):
    template_name = "accounts/password_reset_done.html"


@method_decorator(never_cache, name="dispatch")
class AccountPasswordResetConfirmView(PasswordResetPrivacyHeadersMixin, auth_views.PasswordResetConfirmView):
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("password_reset_complete")

    def dispatch(self, request, *args, **kwargs):
        if not settings.ACCOUNT_RECOVERY_EMAIL_ENABLED:
            response = render(request, "accounts/password_reset_disabled.html", status=503)
        else:
            response = super().dispatch(request, *args, **kwargs)
        response["Referrer-Policy"] = "no-referrer"
        return response


@method_decorator(never_cache, name="dispatch")
class AccountPasswordResetCompleteView(PasswordResetPrivacyHeadersMixin, auth_views.PasswordResetCompleteView):
    template_name = "accounts/password_reset_complete.html"


@transaction.atomic
def _password_reset_throttled(*, email_hash, ip_hash, now):
    cutoff = now - timedelta(hours=1)
    PasswordResetThrottle.objects.filter(updated_at__lt=now - timedelta(days=1)).delete()
    keys = sorted({email_hash, ip_hash})
    created_keys=[]
    for key in keys:
        _,created=PasswordResetThrottle.objects.get_or_create(key=key, defaults={"window_started_at":now,"attempts":0})
        if created:
            created_keys.append(key)
    buckets = {bucket.key:bucket for bucket in PasswordResetThrottle.objects.select_for_update().filter(
        key__in=keys,
    ).order_by("key")}
    limits = {email_hash:3, ip_hash:20}
    if any(bucket.attempts >= limits[key] and bucket.window_started_at >= cutoff for key,bucket in buckets.items()):
        # Do not retain zero-attempt email buckets for arbitrary addresses
        # submitted after the source-IP limit has already been reached.
        PasswordResetThrottle.objects.filter(key__in=created_keys,attempts=0).delete()
        return True
    for key,bucket in buckets.items():
        if bucket.window_started_at < cutoff:
            bucket.window_started_at = now
            bucket.attempts = 1
        else:
            bucket.attempts += 1
        bucket.save(update_fields=("window_started_at","attempts","updated_at"))
    return False

@require_POST
@login_required
def logout_view(request):
    logout(request)
    return redirect("login")

@require_http_methods(["GET", "POST"])
@login_required
def organization_create(request):
    form = OrganizationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        organization = form.save()
        Membership.objects.create(organization=organization, user=request.user, role=Membership.Role.OWNER)
        request.session["organization_id"] = organization.id
        return redirect("dashboard")
    return render(request, "accounts/organization_form.html", {"form": form})

@require_POST
@login_required
def organization_switch(request):
    target = Membership.objects.filter(user=request.user, is_active=True, organization_id=request.POST.get("organization_id")).first()
    if target:
        request.session["organization_id"] = target.organization_id
    else:
        messages.error(request, "You are not an active member of that organization.")
    return redirect("dashboard")

@membership_required()
def dashboard(request):
    from catalog.models import Category, Product, StockLocation
    from inventory.models import StockTransaction, Stocktake, ReorderAlert
    from inventory.services import stock_availability_queryset
    from inventory.services import reorder_recommendations
    from commerce.models import DispatchRequest, GoodsReceipt, PurchaseOrder, Quote, SalesOrder, SalesReturn, SupplierReturn
    from .services import STOCK_ROLES, WRITE_ROLES
    organization = request.membership.organization
    modules = getattr(request, "enabled_modules", set())
    has_inventory = "inventory" in modules
    has_sales = "sales" in modules
    has_purchasing = "purchasing" in modules
    has_catalog = "catalog" in modules
    # Dashboard reads must not create or reconcile alerts. Replenishment
    # recommendations are computed from current stock and inbound quantities.
    recommendations = reorder_recommendations(organization) if has_inventory else []
    active_alerts = list(ReorderAlert.objects.filter(
        rule__organization=organization, status=ReorderAlert.Status.ACTIVE,
        rule__product__organization=organization, rule__location__organization=organization,
    ).select_related("rule__product", "rule__location").order_by("-updated_at", "pk")[:5]) if has_inventory else []
    can_manage = request.membership.role in WRITE_ROLES
    can_manage_stock = request.membership.role in STOCK_ROLES and has_inventory
    todo_tasks = []
    waiting_tasks = []
    if can_manage and has_sales:
        from commerce.dashboard_tasks import ageing_quote_followup_tasks, open_enquiry_tasks
        todo_tasks.extend(open_enquiry_tasks(organization))
        todo_tasks.extend(ageing_quote_followup_tasks(organization))
        for quote in Quote.objects.filter(organization=organization, customer__organization=organization,
                status=Quote.Status.DRAFT).select_related("customer").order_by("created_at", "pk")[:8]:
            todo_tasks.append({"title":"Complete customer quotation", "details":f"{quote.customer.name} · Quote #{quote.pk}", "kind":"Quotation", "href":"/commerce/quotes/"})
    if can_manage and has_purchasing:
        from commerce.dashboard_tasks import overdue_purchase_delivery_tasks
        todo_tasks.extend(overdue_purchase_delivery_tasks(organization))
        for purchase in PurchaseOrder.objects.filter(organization=organization, supplier__organization=organization,
                status=PurchaseOrder.Status.DRAFT).select_related("supplier").order_by("created_at", "pk")[:8]:
            todo_tasks.append({"title":"Review purchase order", "details":f"{purchase.supplier.name} · PO #{purchase.pk}", "kind":"Purchasing", "href":"/commerce/purchases/"})
    if can_manage and has_sales:
        for returned in SalesReturn.objects.filter(organization=organization, order__organization=organization,
                status=SalesReturn.Status.PENDING).select_related("order__customer").order_by("created_at", "pk")[:8]:
            todo_tasks.append({"title":"Inspect customer return", "details":f"{returned.order.customer.name} · Return #{returned.pk}", "kind":"Return", "href":f"/commerce/returns/{returned.pk}/"})
    if can_manage and has_purchasing:
        for returned in SupplierReturn.objects.filter(organization=organization, status=SupplierReturn.Status.PENDING).select_related("purchase_order__supplier").order_by("created_at", "pk")[:8]:
            todo_tasks.append({"title":"Confirm supplier return dispatch", "details":f"{returned.purchase_order.supplier.name} · Return #{returned.pk}", "kind":"Purchasing", "href":f"/commerce/purchases/returns/{returned.pk}/"})
    if can_manage_stock:
        if has_sales:
            for order in SalesOrder.objects.filter(organization=organization, customer__organization=organization,
                    status=SalesOrder.Status.OPEN).select_related("customer").order_by("created_at", "pk")[:8]:
                todo_tasks.append({"title":"Fulfil customer order", "details":f"{order.customer.name} · Order #{order.pk}", "kind":"Sales", "href":f"/commerce/orders/{order.pk}/"})
        if has_inventory:
            for stocktake in Stocktake.objects.filter(organization=organization, location__organization=organization,
                    status=Stocktake.Status.OPEN).select_related("location").order_by("created_at", "pk")[:8]:
                todo_tasks.append({"title":"Continue stocktake", "details":f"{stocktake.location.name} · Stocktake #{stocktake.pk}", "kind":"Stocktake", "href":f"/inventory/stocktakes/{stocktake.pk}/"})
        if has_inventory:
            for recommendation in recommendations[:8]:
                rule = recommendation["rule"]
                todo_tasks.append({"title":"Review replenishment recommendation", "details":f"{rule.product.name} · {rule.location.name}", "kind":"Replenishment", "href":"/inventory/reorder/"})
    if can_manage and has_purchasing:
        for purchase in PurchaseOrder.objects.filter(organization=organization, supplier__organization=organization,
                status=PurchaseOrder.Status.APPROVED, lines__quantity__gt=F("lines__quantity_received"))\
                .select_related("supplier").order_by("created_at", "pk").distinct()[:8]:
            waiting_tasks.append({"title":"Supplier delivery outstanding", "details":f"{purchase.supplier.name} · PO #{purchase.pk}", "kind":"Purchasing", "href":"/commerce/purchases/"})
    if can_manage and has_sales:
        for quote in Quote.objects.filter(organization=organization, customer__organization=organization,
                status=Quote.Status.SENT).select_related("customer").order_by("created_at", "pk")[:8]:
            waiting_tasks.append({"title":"Customer response outstanding", "details":f"{quote.customer.name} · Quote #{quote.pk}", "kind":"Quotation", "href":"/commerce/quotes/"})
    completed_tasks = []
    if has_purchasing:
        for receipt in GoodsReceipt.objects.filter(organization=organization, purchase_order__organization=organization).select_related("purchase_order__supplier").order_by("-created_at", "-pk")[:5]:
            completed_tasks.append({"title":"Stock receipt recorded", "details":f"{receipt.purchase_order.supplier.name} · PO #{receipt.purchase_order_id}", "kind":"Receiving", "created_at":receipt.created_at, "href":"/commerce/purchases/"})
    if has_sales:
        for dispatch in DispatchRequest.objects.filter(organization=organization).filter(
            Q(sales_order__isnull=True) | Q(sales_order__organization=organization)
        ).select_related("sales_order__customer").order_by("-created_at", "-pk")[:5]:
            customer = dispatch.sales_order.customer.name if dispatch.sales_order_id else dispatch.customer_name_snapshot
            completed_tasks.append({"title":"Customer order dispatched", "details":f"{customer} · Order #{dispatch.sales_order_id}" if dispatch.sales_order_id else customer, "kind":"Dispatch", "created_at":dispatch.created_at, "href":"/commerce/orders/"})
        for returned in SalesReturn.objects.filter(organization=organization, status__in=(SalesReturn.Status.ACCEPTED, SalesReturn.Status.REJECTED), reviewed_at__isnull=False).select_related("order__customer").order_by("-reviewed_at", "-pk")[:5]:
            completed_tasks.append({"title":"Customer return reviewed", "details":f"{returned.order.customer.name} · Return #{returned.pk}", "kind":"Return", "created_at":returned.reviewed_at, "href":f"/commerce/returns/{returned.pk}/"})
    if has_purchasing:
        for returned in SupplierReturn.objects.filter(organization=organization, status=SupplierReturn.Status.DISPATCHED, dispatched_at__isnull=False).select_related("purchase_order__supplier").order_by("-dispatched_at", "-pk")[:5]:
            completed_tasks.append({"title":"Supplier return dispatched", "details":f"{returned.purchase_order.supplier.name} · Return #{returned.pk}", "kind":"Purchasing", "created_at":returned.dispatched_at, "href":f"/commerce/purchases/returns/{returned.pk}/"})
    if has_inventory:
        for stocktake in Stocktake.objects.filter(organization=organization, status=Stocktake.Status.POSTED).select_related("location").order_by("-posted_at", "-pk")[:5]:
            completed_tasks.append({"title":"Stocktake posted", "details":f"{stocktake.location.name} · Stocktake #{stocktake.pk}", "kind":"Stocktake", "created_at":stocktake.posted_at, "href":f"/inventory/stocktakes/{stocktake.pk}/"})
    completed_tasks.sort(key=lambda task: task["created_at"], reverse=True)
    completed_tasks = completed_tasks[:12]
    return render(request, "dashboard.html", {
        "product_count": Product.objects.filter(organization=organization, is_archived=False).count() if has_catalog else 0,
        "category_count": Category.objects.filter(organization=organization).count() if has_catalog else 0,
        "location_count": StockLocation.objects.filter(organization=organization, is_active=True).count() if has_catalog else 0,
        "movement_count": StockTransaction.objects.filter(organization=organization).count() if has_inventory else 0,
        "low_stock_count": stock_availability_queryset(organization).filter(available__lte=0).count() if has_inventory else 0,
        "reorder_alert_count": len(recommendations),
        "active_reorder_alerts": active_alerts,
        "todo_tasks": todo_tasks[:30],
        "waiting_tasks": waiting_tasks[:20],
        "completed_tasks": completed_tasks,
        "can_manage_commerce": can_manage and has_sales,
        "can_manage_catalog": request.membership.role in WRITE_ROLES and has_catalog,
        "can_manage_stock": can_manage_stock,
        "has_catalog": has_catalog,
        "has_inventory": has_inventory,
        "has_sales": has_sales,
        "has_purchasing": has_purchasing,
    })

@membership_required()
@require_http_methods(["GET","POST"])
def workspace_search(request):
    """Search common operational records in the active tenant only."""
    from catalog.services import search_products
    from commerce.models import Party, PurchaseOrder, Quote, SalesOrder, SalesEnquiry, SalesReturn, SupplierReturn
    organization=request.membership.organization
    enabled=request.enabled_modules
    query=(request.POST.get("q","") if request.method=="POST" else "").strip()[:120]
    results={"products":[],"customers":[],"suppliers":[],"orders":[],"quotes":[],"purchase_orders":[],
        "enquiries":[],"sales_returns":[],"supplier_returns":[]}
    if query:
        if "catalog" in enabled:
            results["products"]=list(search_products(organization=organization,query=query).order_by("name","pk")[:8])
        if "parties" in enabled:
            party_filter=Q(name__icontains=query)|Q(email__icontains=query)|Q(phone__icontains=query)
            results["customers"]=list(Party.objects.filter(organization=organization,kind=Party.Kind.CUSTOMER).filter(party_filter).order_by("is_archived","name","pk")[:8])
            results["suppliers"]=list(Party.objects.filter(organization=organization,kind=Party.Kind.SUPPLIER).filter(party_filter).order_by("is_archived","name","pk")[:8])
        numeric_id=int(query) if query.isdecimal() and len(query)<=12 else None
        if "sales" in enabled:
            orders=SalesOrder.objects.filter(organization=organization,customer__organization=organization).select_related("customer","location")
            quotes=Quote.objects.filter(organization=organization,customer__organization=organization).select_related("customer")
            enquiries=SalesEnquiry.objects.filter(organization=organization).select_related("customer")
            sales_returns=SalesReturn.objects.filter(organization=organization,order__organization=organization,
                order__customer__organization=organization).select_related("order__customer","order__location")
            if numeric_id is not None:
                orders=orders.filter(Q(pk=numeric_id)|Q(customer__name__icontains=query))
                quotes=quotes.filter(Q(pk=numeric_id)|Q(customer__name__icontains=query))
                enquiries=enquiries.filter(Q(pk=numeric_id)|Q(customer__name__icontains=query)|Q(contact_name__icontains=query)|Q(contact_email__icontains=query)|Q(contact_phone__icontains=query))
                sales_returns=sales_returns.filter(Q(pk=numeric_id)|Q(order__customer__name__icontains=query))
            else:
                orders=orders.filter(customer__name__icontains=query)
                quotes=quotes.filter(customer__name__icontains=query)
                enquiries=enquiries.filter(Q(customer__name__icontains=query)|Q(contact_name__icontains=query)|Q(contact_email__icontains=query)|Q(contact_phone__icontains=query))
                sales_returns=sales_returns.filter(order__customer__name__icontains=query)
            results["orders"]=list(orders.order_by("-created_at","-pk")[:8])
            results["quotes"]=list(quotes.order_by("-created_at","-pk")[:8])
            results["enquiries"]=list(enquiries.order_by("-created_at","-pk")[:8])
            results["sales_returns"]=list(sales_returns.order_by("-created_at","-pk")[:8])
        if "purchasing" in enabled:
            purchases=PurchaseOrder.objects.filter(organization=organization,supplier__organization=organization).select_related("supplier","location")
            supplier_returns=SupplierReturn.objects.filter(organization=organization,purchase_order__organization=organization,
                purchase_order__supplier__organization=organization).select_related("purchase_order__supplier","purchase_order__location")
            if numeric_id is not None:
                purchases=purchases.filter(Q(pk=numeric_id)|Q(supplier__name__icontains=query))
                supplier_returns=supplier_returns.filter(Q(pk=numeric_id)|Q(purchase_order__supplier__name__icontains=query))
            else:
                purchases=purchases.filter(supplier__name__icontains=query)
                supplier_returns=supplier_returns.filter(purchase_order__supplier__name__icontains=query)
            results["purchase_orders"]=list(purchases.order_by("-created_at","-pk")[:8])
            results["supplier_returns"]=list(supplier_returns.order_by("-created_at","-pk")[:8])
    response=render(request,"workspace_search.html",{"query":query,"results":results})
    response["Cache-Control"]="private, no-store"
    return response
