import uuid
from decimal import Decimal, InvalidOperation
from django import forms
from catalog.models import Product, StockLocation
from .models import StocktakeLine

class StockTransactionForm(forms.Form):
    kind = forms.ChoiceField(choices=(("receive", "Receive stock"), ("issue", "Issue stock"), ("adjust", "Adjustment"), ("transfer", "Transfer")))
    product = forms.ModelChoiceField(queryset=Product.objects.none())
    source_location = forms.ModelChoiceField(queryset=StockLocation.objects.none(), label="Location")
    destination_location = forms.ModelChoiceField(queryset=StockLocation.objects.none(), required=False, label="Destination location")
    quantity = forms.CharField(max_length=24, help_text="Use a positive quantity. For an adjustment, prefix a reduction with a minus sign.")
    reason = forms.CharField(max_length=240)
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial = {**self.initial, "idempotency_key": uuid.uuid4()}
        self.fields["product"].queryset = Product.objects.filter(organization=organization, is_archived=False)
        self.fields["source_location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)
        self.fields["destination_location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)
    def clean_quantity(self):
        try:
            value = Decimal(self.cleaned_data["quantity"])
        except (InvalidOperation, TypeError):
            raise forms.ValidationError("Enter a valid quantity.")
        if not value.is_finite() or value == 0 or value.as_tuple().exponent < -3:
            raise forms.ValidationError("Quantity must be non-zero with at most three decimal places.")
        if abs(value) > Decimal("999999999999999.999"):
            raise forms.ValidationError("Quantity is too large.")
        return value
    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") == "transfer":
            target = cleaned.get("destination_location")
            if target is None:
                self.add_error("destination_location", "Choose a destination for a transfer.")
            elif target.pk == getattr(cleaned.get("source_location"), "pk", None):
                self.add_error("destination_location", "Choose a different destination location.")
        elif cleaned.get("destination_location"):
            self.add_error("destination_location", "A destination is only used for transfers.")
        return cleaned

from .models import ReorderRule

class ReorderRuleForm(forms.ModelForm):
    class Meta:
        model = ReorderRule
        fields = ("product", "location", "reorder_point", "target_level", "is_enabled")
        widgets = {
            "reorder_point": forms.NumberInput(attrs={"step": "0.001", "min": "0"}),
            "target_level": forms.NumberInput(attrs={"step": "0.001", "min": "0"}),
        }
        help_texts = {
            "reorder_point": "Show a suggestion when projected stock is at or below this level.",
            "target_level": "Suggested quantity aims to raise projected stock to this level.",
        }

    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        self.fields["product"].queryset = Product.objects.filter(organization=organization, is_archived=False)
        self.fields["location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)

    def clean(self):
        cleaned = super().clean()
        point = cleaned.get("reorder_point")
        target = cleaned.get("target_level")
        if point is not None and target is not None and target <= point:
            self.add_error("target_level", "Target level must be above the reorder point.")
        return cleaned

    def save(self, commit=True):
        rule = super().save(commit=False)
        rule.organization = self.organization
        if commit:
            rule.save()
            self.save_m2m()
        return rule

class StocktakeStartForm(forms.Form):
    location = forms.ModelChoiceField(queryset=StockLocation.objects.none())
    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)

class StocktakeCountForm(forms.ModelForm):
    class Meta:
        model = StocktakeLine
        fields = ("counted_quantity",)
        widgets = {"counted_quantity": forms.NumberInput(attrs={"min": "0", "step": "0.001"})}
