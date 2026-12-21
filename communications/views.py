from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.models import Membership
from accounts.services import WRITE_ROLES, membership_required
from .forms import MessageApprovalForm, MessageCancelForm, OutboundMessageForm
from .models import OutboundMessage
from .services import CommunicationError, approve_message, cancel_message, create_draft, dispatch_message


@membership_required()
@never_cache
@require_GET
def message_list(request):
    organization = request.membership.organization
    rows = OutboundMessage.objects.filter(organization=organization).select_related("party", "created_by", "approved_by")[:100]
    return render(request, "communications/list.html", {"messages_list": rows})


@membership_required(WRITE_ROLES)
@never_cache
@require_http_methods(["GET", "POST"])
def message_create(request):
    organization = request.membership.organization
    initial = None
    if request.method == "GET" and request.GET.get("sales_order") and request.GET.get("sales_enquiry"):
        raise Http404
    if request.method == "GET" and request.GET.get("sales_order"):
        from commerce.models import SalesOrder
        order = get_object_or_404(SalesOrder.objects.filter(organization=organization)
            .select_related("customer", "location"), pk=request.GET.get("sales_order"))
        if not order.customer.email:
            messages.error(request, "Add a customer email address before preparing an update.")
        else:
            lines = order.lines.select_related("product").order_by("pk")
            item_lines = [f"- {line.description or line.product.name}: {line.quantity} {line.product.unit}" for line in lines]
            body = (
                f"Hello {order.customer.name},\n\n"
                f"Here is a status update about sales order #{order.pk}. "
                f"Its current status is {order.get_status_display()} for {order.location.name}.\n"
            )
            if item_lines:
                body += "\nItems recorded on the order:\n" + "\n".join(item_lines) + "\n"
            body += "\nPlease reply if you have a question.\n"
            initial = {
                "kind": OutboundMessage.Kind.CUSTOMER,
                "party": order.customer_id,
                "subject": f"Update about sales order #{order.pk}",
                "body": body,
            }
    elif request.method == "GET" and request.GET.get("sales_enquiry"):
        from commerce.models import SalesEnquiry
        enquiry = get_object_or_404(SalesEnquiry.objects.filter(
            organization=organization,
            status__in=(SalesEnquiry.Status.NEW, SalesEnquiry.Status.IN_PROGRESS),
            customer__organization=organization,
            customer__kind="customer",
            customer__is_archived=False,
        ).select_related("customer"), pk=request.GET.get("sales_enquiry"))
        contact_email = (enquiry.contact_email or "").strip().casefold()
        customer_email = (enquiry.customer.email or "").strip().casefold()
        if not contact_email or not customer_email or contact_email != customer_email:
            raise Http404
        recipient_name = (enquiry.contact_name or "").strip() or enquiry.customer.name
        initial = {
            "kind": OutboundMessage.Kind.CUSTOMER,
            "party": enquiry.customer_id,
            "subject": f"Thank you for your enquiry #{enquiry.pk}",
            "body": (
                f"Hello {recipient_name},\n\n"
                f"Thank you for contacting us about \"{enquiry.subject}\". "
                f"We have received enquiry #{enquiry.pk} and our team is reviewing the details. "
                "We will follow up once the requested information has been checked.\n\n"
                "Kind regards,\n"
                f"{organization.name}\n"
            ),
        }
    form = OutboundMessageForm(request.POST or None, organization=organization, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            message = create_draft(organization=organization, actor=request.user,
                kind=data["kind"], party_id=data["party"].pk, subject=data["subject"], body=data["body"])
        except CommunicationError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Message saved as a draft. It has not been approved or sent.")
            return redirect("communications_detail", message_id=message.pk)
    return render(request, "communications/form.html", {"form": form})


@membership_required()
@never_cache
@require_GET
def message_detail(request, message_id):
    message = get_object_or_404(OutboundMessage.objects.filter(
        organization=request.membership.organization,
    ).select_related("party", "created_by", "approved_by").prefetch_related("attempts"), pk=message_id)
    can_manage = request.membership.role in WRITE_ROLES
    approval_form = MessageApprovalForm() if can_manage and message.status == OutboundMessage.Status.DRAFT else None
    cancel_form = MessageCancelForm() if can_manage and message.status in {
        OutboundMessage.Status.DRAFT, OutboundMessage.Status.APPROVED, OutboundMessage.Status.FAILED,
    } else None
    return render(request, "communications/detail.html", {
        "message_item": message, "can_manage": can_manage,
        "approval_form": approval_form, "cancel_form": cancel_form,
    })


@membership_required(WRITE_ROLES)
@never_cache
@require_POST
def message_approve(request, message_id):
    form = MessageApprovalForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Record a contact basis and confirm authority to contact before approval.")
    else:
        try:
            approve_message(organization=request.membership.organization, actor=request.user, message_id=message_id,
                acknowledged=form.cleaned_data["acknowledge"], basis=form.cleaned_data["basis"])
        except CommunicationError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Message approved. This records your approval, not recipient consent or delivery.")
    return redirect("communications_detail", message_id=message_id)


@membership_required(WRITE_ROLES)
@never_cache
@require_POST
def message_send(request, message_id):
    try:
        message, sent = dispatch_message(organization=request.membership.organization, actor=request.user, message_id=message_id)
    except CommunicationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Email delivery submitted." if sent else "No duplicate send was started; review the current message status.")
    return redirect("communications_detail", message_id=message_id)


@membership_required(WRITE_ROLES)
@never_cache
@require_POST
def message_cancel(request, message_id):
    form = MessageCancelForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Confirm cancellation first.")
    else:
        try:
            cancel_message(organization=request.membership.organization, actor=request.user, message_id=message_id)
        except CommunicationError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Unsent message cancelled. History is retained.")
    return redirect("communications_detail", message_id=message_id)
