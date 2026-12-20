from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from datetime import timedelta
import hashlib, hmac
from .forms import OrganizationForm, SignupForm
from .models import LoginAttempt, Membership, Organization
from .services import membership_required

def landing(request):
    return redirect("dashboard") if request.user.is_authenticated else redirect("login")

@require_http_methods(["GET", "POST"])
def signup(request):
    if not settings.PUBLIC_SIGNUP_ENABLED:
        raise Http404
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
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
    return render(request, "accounts/signup.html", {"form": form})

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
        identifier_failures=LoginAttempt.objects.filter(identifier_hash=identifier_hash,attempted_at__gte=cutoff).count()
        address_failures=LoginAttempt.objects.filter(ip_hash=ip_hash,attempted_at__gte=cutoff).count()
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
        LoginAttempt.objects.create(identifier_hash=identifier_hash,ip_hash=ip_hash)
        error = "Email or password was not recognized."
    return render(request, "accounts/login.html", {"error": error})

def _login_digest(kind,value):
    key=settings.SECRET_KEY.encode("utf-8")
    return hmac.new(key,f"login:{kind}:{value}".encode("utf-8"),hashlib.sha256).hexdigest()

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
    from inventory.models import StockTransaction
    from inventory.services import stock_availability_queryset
    from inventory.alerts import reconcile_reorder_alerts
    from .services import STOCK_ROLES, WRITE_ROLES
    organization = request.membership.organization
    active_alerts, recommendations = reconcile_reorder_alerts(organization)
    return render(request, "dashboard.html", {
        "product_count": Product.objects.filter(organization=organization, is_archived=False).count(),
        "category_count": Category.objects.filter(organization=organization).count(),
        "location_count": StockLocation.objects.filter(organization=organization, is_active=True).count(),
        "movement_count": StockTransaction.objects.filter(organization=organization).count(),
        "low_stock_count": stock_availability_queryset(organization).filter(available__lte=0).count(),
        "reorder_alert_count": len(recommendations),
        "active_reorder_alerts": [alert for alert in active_alerts if alert.status == "active"][:5],
        "organizations": Membership.objects.filter(user=request.user, is_active=True).select_related("organization"),
        "can_manage_catalog": request.membership.role in WRITE_ROLES,
        "can_manage_stock": request.membership.role in STOCK_ROLES,
    })
