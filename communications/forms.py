from django import forms

from accounts.models import Membership
from commerce.models import Party
from .models import OutboundMessage


class OutboundMessageForm(forms.ModelForm):
    class Meta:
        model = OutboundMessage
        fields = ("kind", "party", "subject", "body")
        widgets = {
            "kind": forms.Select(attrs={"class": "input"}),
            "party": forms.Select(attrs={"class": "input"}),
            "subject": forms.TextInput(attrs={"class": "input", "maxlength": 180}),
            "body": forms.Textarea(attrs={"class": "input", "rows": 8, "maxlength": 8000}),
        }

    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        self.fields["party"].queryset = Party.objects.filter(organization=organization, is_archived=False).order_by("kind", "name", "pk")
        self.fields["kind"].choices = [
            (OutboundMessage.Kind.CUSTOMER, "Customer"),
            (OutboundMessage.Kind.SUPPLIER, "Supplier"),
        ]

    def clean(self):
        data = super().clean()
        party, kind = data.get("party"), data.get("kind")
        expected = Party.Kind.CUSTOMER if kind == OutboundMessage.Kind.CUSTOMER else Party.Kind.SUPPLIER
        if party:
            if party.kind != expected:
                self.add_error("party", f"Choose a {expected} record for this message.")
            if not party.email:
                self.add_error("party", "Add an email address to this customer or supplier first.")
        subject = data.get("subject", "")
        if "\r" in subject or "\n" in subject:
            self.add_error("subject", "Enter a subject on one line.")
        return data


class MessageApprovalForm(forms.Form):
    acknowledge = forms.BooleanField(required=True, label="I have permission and a valid basis to contact this recipient.")
    basis = forms.CharField(max_length=180, label="Contact basis or reference", widget=forms.TextInput(attrs={"class": "input", "maxlength": 180}))

    def clean_basis(self):
        value = self.cleaned_data["basis"].strip()
        if not value:
            raise forms.ValidationError("Record the contact basis or an internal reference.")
        return value


class MessageCancelForm(forms.Form):
    confirm = forms.BooleanField(required=True, label="Cancel this unsent message.")
