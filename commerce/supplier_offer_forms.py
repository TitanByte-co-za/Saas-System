import json
from decimal import Decimal

from django import forms

from catalog.models import Product
from .models import Party, SupplierOfferObservation


class SupplierOfferObservationForm(forms.Form):
    supplier=forms.ModelChoiceField(queryset=Party.objects.none(),label="Supplier")
    product=forms.ModelChoiceField(queryset=Product.objects.none(),label="Product")
    evidence_type=forms.ChoiceField(choices=SupplierOfferObservation.EvidenceType.choices,
        help_text="Use estimate for unconfirmed amounts and historical for past purchase/reference information.")
    unit_price_amount=forms.DecimalField(max_digits=20,decimal_places=6,min_value=Decimal("0"),
        label="Unit amount",help_text="Amount before any unconfigured tax or commercial additions.")
    currency_code=forms.CharField(max_length=3,min_length=3,label="Currency code",
        help_text="Enter the three-letter currency label from the source. Format is checked; membership in ISO 4217 is not verified, and different labels are not converted or compared.")
    quantity_threshold=forms.DecimalField(max_digits=18,decimal_places=3,min_value=Decimal("0.001"),initial=Decimal("1.000"),
        label="Minimum quantity",help_text="This price observation applies from this product quantity and unit.")
    unit_snapshot=forms.CharField(max_length=24,widget=forms.HiddenInput)
    availability=forms.ChoiceField(choices=SupplierOfferObservation.Availability.choices,
        help_text="Availability is a recorded supplier statement or unverified label, not a live check.")
    provenance=forms.CharField(max_length=240,label="Source / reference",
        help_text="For example: supplier quote number, email date, purchase order, or why this is an estimate.")
    valid_until=forms.DateField(required=False,label="Quote valid until",
        help_text="Optional. Without an expiry date the supplier quote is labelled expiry unknown.",
        widget=forms.DateInput(attrs={"type":"date"}))

    def __init__(self,*args,organization,initial_product=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.organization=organization
        self.fields["supplier"].queryset=Party.objects.filter(organization=organization,kind=Party.Kind.SUPPLIER,
            is_archived=False).order_by("name","pk")
        self.fields["product"].queryset=Product.objects.filter(organization=organization,is_archived=False).order_by("name","pk")
        self.fields["product"].label_from_instance=lambda product:f"{product} ({product.unit})"
        unit_map=json.dumps(dict(self.fields["product"].queryset.values_list("pk","unit")))
        self.fields["product"].widget.attrs["data-unit-map"]=unit_map
        selected=self.data.get("product") if self.is_bound else self.initial.get("product",getattr(initial_product,"pk",None))
        if selected:
            product=Product.objects.filter(organization=organization,is_archived=False,pk=selected).only("pk","unit").first()
            if product:
                self.initial["product"]=product.pk
                unit=product.unit
                self.initial["unit_snapshot"]=unit

    def clean_currency_code(self):
        code=self.cleaned_data["currency_code"].strip().upper()
        if not code.isascii() or len(code)!=3 or not code.isalpha():
            raise forms.ValidationError("Enter a three-letter currency code using A to Z.")
        return code

    def clean_provenance(self):
        value=self.cleaned_data["provenance"].strip()
        if not value:
            raise forms.ValidationError("Record where this information came from.")
        return value

    def clean(self):
        cleaned=super().clean()
        if cleaned.get("evidence_type")!=SupplierOfferObservation.EvidenceType.SUPPLIER_QUOTE and cleaned.get("availability") not in (
            SupplierOfferObservation.Availability.UNKNOWN,SupplierOfferObservation.Availability.UNVERIFIED,
        ):
            self.add_error("availability","Historical and estimated records cannot claim current supplier availability. Use unknown or unverified.")
        return cleaned
