"""Read-only, bounded dashboard tasks assembled from workspace records."""

from datetime import timedelta
from decimal import Decimal

from django.db.models import F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import SalesEnquiry


def open_enquiry_tasks(organization):
    """Return manager-facing action rows for this workspace's open enquiries.

    The dashboard caller is responsible for exposing these rows only to users
    with the workspace's commerce-management role.
    """
    enquiries=(SalesEnquiry.objects.filter(
        organization=organization,
        status__in=(SalesEnquiry.Status.NEW,SalesEnquiry.Status.IN_PROGRESS),
    ).order_by("priority","created_at","pk")[:8])
    tasks=[]
    for enquiry in enquiries:
        subject=enquiry.subject
        if enquiry.priority==SalesEnquiry.Priority.HIGH:
            subject=f"High priority · {subject}"
        tasks.append({
            "title":"Process customer enquiry" if enquiry.status==SalesEnquiry.Status.NEW else "Continue customer enquiry",
            "details":f"{subject} · Enquiry #{enquiry.pk}",
            "kind":"Enquiry",
            "href":f"/commerce/enquiries/{enquiry.pk}/",
        })
    return tasks


def ageing_quote_followup_tasks(organization, *, now=None, age_days=7):
    """Flag unanswered sent quotes for a human follow-up review.

    This is deliberately a read-only dashboard suggestion: it does not send,
    draft, or change a quote. Newly marked sent quotes are aged from their
    persisted sent timestamp. Older sent records without that timestamp use
    creation time as a conservative fallback. The cap keeps dashboard work
    bounded.
    """
    from .models import Quote

    now = now or timezone.now()
    cutoff = now - timedelta(days=age_days)
    quotes = Quote.objects.filter(
        organization=organization,
        customer__organization=organization,
        status=Quote.Status.SENT,
    ).filter(
        Q(sent_at__lte=cutoff) | Q(sent_at__isnull=True, created_at__lte=cutoff),
    ).select_related("customer").order_by("sent_at", "created_at", "pk")[:8]
    return [{
        "title": "Follow up on quotation",
        "details": f"{quote.customer.name} · Quote #{quote.pk} · sent at least {age_days} days ago",
        "kind": "Follow up",
        "href": "/commerce/quotes/",
    } for quote in quotes]


def overdue_purchase_delivery_tasks(organization, *, today=None):
    """Return bounded review tasks for late, still-open supplier deliveries.

    The ETA is entered by staff from supplier information. This does not
    contact a supplier or update stock and only exposes workspace-local POs.
    """
    from .models import PurchaseOrder

    today=today or timezone.localdate()
    orders=(PurchaseOrder.objects.filter(
        organization=organization,
        supplier__organization=organization,
        status=PurchaseOrder.Status.APPROVED,
        expected_delivery_date__lt=today,
    ).annotate(
        ordered_quantity=Coalesce(Sum("lines__quantity"),Value(Decimal("0"))),
        received_quantity=Coalesce(Sum("lines__quantity_received"),Value(Decimal("0"))),
    ).filter(
        ordered_quantity__gt=F("received_quantity"),
    ).select_related("supplier").order_by("expected_delivery_date","pk")[:8])
    return [{
        "title":"Check overdue supplier delivery",
        "details":f"{order.supplier.name} · PO #{order.pk} · expected {order.expected_delivery_date.isoformat()}",
        "kind":"Purchasing",
        "href":"/commerce/purchases/",
    } for order in orders]
