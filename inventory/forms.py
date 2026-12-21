import uuid
from decimal import Decimal, InvalidOperation
from django import forms
from catalog.models import Product, ProductCode, StockLocation
from .models import StocktakeLine

class StockTransactionForm(forms.Form):
    kind = forms.ChoiceField(choices=(("receive", "Receive stock"), ("issue", "Issue stock"), ("adjust", "Adjustment"), ("transfer", "Transfer")))
    adjustment_mode = forms.ChoiceField(choices=(("delta", "Record a change amount"), ("count", "Set actual on-hand quantity")), required=False, initial="delta", label="Adjustment method")
    scan_code = forms.CharField(max_length=64, required=False, label="Scan product code", help_text="Use a keyboard barcode scanner, camera, or type a primary or alternate stock code.", widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "off", "data-camera-scan": "fill"}))
    product = forms.ModelChoiceField(queryset=Product.objects.none(), required=False)
    expected_unit = forms.CharField(max_length=24, widget=forms.HiddenInput)
    source_location = forms.ModelChoiceField(queryset=StockLocation.objects.none(), label="Location")
    destination_location = forms.ModelChoiceField(queryset=StockLocation.objects.none(), required=False, label="Destination location")
    quantity = forms.CharField(max_length=24, help_text="Use positive quantities for receive, issue, and transfer. Delta adjustments accept signed changes; count adjustments take the actual non-negative on-hand quantity.")
    reason = forms.CharField(max_length=240)
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization
        if not self.is_bound:
            self.initial = {**self.initial, "idempotency_key": uuid.uuid4()}
        self.fields["product"].queryset = Product.objects.filter(organization=organization, is_archived=False)
        self.fields["product"].label_from_instance = lambda product: f"{product} ({product.unit})"
        self.fields["product"].widget.attrs["data-unit-map"] = __import__("json").dumps(dict(self.fields["product"].queryset.values_list("pk", "unit")))
        self.fields["scan_code"].widget.attrs["data-code-map"] = __import__("json").dumps({code: [product_id, unit] for code, product_id, unit in ProductCode.objects.filter(organization=organization, product__is_archived=False).values_list("code", "product_id", "product__unit")})
        if not self.is_bound and self.initial.get("product"):
            self.initial.setdefault("expected_unit", Product.objects.filter(pk=self.initial["product"], organization=organization).values_list("unit", flat=True).first() or "")
        self.fields["source_location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)
        self.fields["destination_location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)
    def clean_quantity(self):
        try:
            value = Decimal(self.cleaned_data["quantity"])
        except (InvalidOperation, TypeError):
            raise forms.ValidationError("Enter a valid quantity.")
        is_count=self.data.get("kind")=="adjust" and self.data.get("adjustment_mode","delta")=="count"
        if not value.is_finite() or (value < 0 if is_count else value == 0) or value.as_tuple().exponent < -3:
            raise forms.ValidationError("Quantity must be non-zero with at most three decimal places.")
        if abs(value) > Decimal("999999999999999.999"):
            raise forms.ValidationError("Quantity is too large.")
        return value
    def clean(self):
        cleaned = super().clean()
        if cleaned.get("adjustment_mode") == "count" and cleaned.get("kind") != "adjust":
            self.add_error("adjustment_mode", "Set actual on-hand quantity is available only for adjustments.")
        if cleaned.get("quantity") is not None and cleaned["quantity"] < 0 and cleaned.get("kind") in ("receive", "issue", "transfer"):
            self.add_error("quantity", "Enter a positive quantity for receiving, issuing, or transferring stock.")
        scan_code = cleaned.get("scan_code", "").strip()
        if scan_code:
            normalized = "".join(scan_code.split()).upper()
            product_code = ProductCode.objects.filter(
                organization=self.organization, code=normalized,
                product__organization=self.organization, product__is_archived=False,
            ).select_related("product").first()
            if product_code is None:
                self.add_error("scan_code", "No active product has this stock code in the current workspace.")
            elif cleaned.get("product") and cleaned["product"].pk != product_code.product_id:
                self.add_error("scan_code", "The scanned code does not match the selected product.")
            else:
                cleaned["product"] = product_code.product
        elif not cleaned.get("product"):
            self.add_error("product", "Choose a product or scan its stock code.")
        if cleaned.get("product") and cleaned.get("expected_unit") is None:
            self.add_error("product", "Product selection changed. Please reselect the product and try again.")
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
    expected_unit = forms.CharField(max_length=24, required=False, widget=forms.HiddenInput)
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
        self.fields["product"].label_from_instance = lambda product: f"{product} ({product.unit})"
        self.fields["product"].widget.attrs["data-unit-map"] = __import__("json").dumps(dict(self.fields["product"].queryset.values_list("pk", "unit")))
        product_id = self.initial.get("product")
        if not self.is_bound and product_id:
            self.initial.setdefault("expected_unit", Product.objects.filter(pk=product_id,organization=organization).values_list("unit",flat=True).first() or "")
        self.fields["location"].queryset = StockLocation.objects.filter(organization=organization, is_active=True)

    def clean(self):
        cleaned = super().clean()
        point = cleaned.get("reorder_point")
        target = cleaned.get("target_level")
        product = cleaned.get("product")
        if product and not cleaned.get("expected_unit"):
            self.add_error("product", "Product selection changed or this form is stale. Please reselect the product and try again.")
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

class StocktakeCycleStartForm(forms.Form):
    name=forms.CharField(max_length=120,initial="",label="Cycle name")
    locations=forms.ModelMultipleChoiceField(
        queryset=StockLocation.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        help_text="Select 2 to 20 active locations. Each location is counted and posted independently.",
    )
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["locations"].queryset=StockLocation.objects.filter(organization=organization,is_active=True).order_by("name","pk")
    def clean_name(self):
        name=self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Enter a name for this stocktake cycle.")
        return name
    def clean_locations(self):
        locations=self.cleaned_data["locations"]
        if not 2<=locations.count()<=20:
            raise forms.ValidationError("Select between 2 and 20 active locations.")
        return locations

class StocktakeCountForm(forms.ModelForm):
    class Meta:
        model = StocktakeLine
        fields = ("counted_quantity",)
        widgets = {"counted_quantity": forms.NumberInput(attrs={"min": "0", "step": "0.001"})}
