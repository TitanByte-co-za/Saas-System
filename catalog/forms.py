import re
from django import forms
from .codes import validate_code
from .models import Category, Product, StockLocation

class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ("name", "code_prefix")
    def clean_code_prefix(self):
        value = self.cleaned_data["code_prefix"].upper().strip()
        if not re.fullmatch(r"[A-Z0-9]{3}", value):
            raise forms.ValidationError("Use exactly three letters or numbers.")
        return value

class ProductForm(forms.Form):
    category = forms.ModelChoiceField(queryset=Category.objects.none())
    name = forms.CharField(max_length=200)
    existing_code = forms.CharField(max_length=64, required=False, help_text="Leave blank to generate a new stock code.")
    alternate_codes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}), help_text="One alternate code per line.")
    unit = forms.CharField(max_length=24, initial="each")
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.filter(organization=organization)
    def clean_existing_code(self):
        value = self.cleaned_data.get("existing_code", "")
        if not value:
            return ""
        try:
            return validate_code(value)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from error
    def clean_alternate_codes(self):
        values = []
        for line in self.cleaned_data.get("alternate_codes", "").splitlines():
            if not line.strip():
                continue
            try:
                code = validate_code(line)
            except ValueError as error:
                raise forms.ValidationError(str(error)) from error
            if code in values or code == self.cleaned_data.get("existing_code"):
                raise forms.ValidationError("Each product code must be unique.")
            values.append(code)
        return values

class ProductEditForm(forms.Form):
    category = forms.ModelChoiceField(queryset=Category.objects.none())
    name = forms.CharField(max_length=200)
    alternate_codes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}), help_text="One alternate code per line. Existing codes cannot be removed.")
    unit = forms.CharField(max_length=24,help_text="After stock or commercial quantities have been recorded, this unit is locked to preserve the meaning of history.")
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    def __init__(self, *args, organization, product, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.filter(organization=organization)
        if not self.is_bound:
            self.initial = {**self.initial, "category": product.category_id, "name": product.name,
                            "alternate_codes": "\n".join(product.codes.filter(is_primary=False).values_list("code", flat=True)),
                            "unit": product.unit, "description": product.description}
        self.fields["unit"].initial=product.unit
        from .services import product_has_quantity_history
        if product_has_quantity_history(product):
            self.fields["unit"].disabled=True
            self.fields["unit"].help_text="Locked because this product already has stock or commercial quantity history. Create a new product to use another unit."
        self.primary_code = product.codes.get(is_primary=True).code
    def clean_alternate_codes(self):
        values = []
        for line in self.cleaned_data.get("alternate_codes", "").splitlines():
            if not line.strip():
                continue
            try:
                code = validate_code(line)
            except ValueError as error:
                raise forms.ValidationError(str(error)) from error
            if code in values:
                raise forms.ValidationError("Each product code must be unique.")
            values.append(code)
        if self.primary_code in values:
            raise forms.ValidationError("The primary code cannot also be an alternate code.")
        return values

class BulkProductEditForm(forms.Form):
    products = forms.ModelMultipleChoiceField(queryset=Product.objects.none(), widget=forms.MultipleHiddenInput)
    category = forms.ModelChoiceField(queryset=Category.objects.none(), required=False, empty_label="Leave unchanged")
    unit = forms.CharField(max_length=24, required=False, help_text="Leave blank to keep each product's current unit. Products with stock or commercial quantity history cannot change units.")
    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["products"].queryset = Product.objects.filter(organization=organization,is_archived=False).order_by("pk")
        self.fields["category"].queryset = Category.objects.filter(organization=organization)
    def clean_products(self):
        products=self.cleaned_data["products"]
        if products.count()>50:
            raise forms.ValidationError("Select no more than 50 products at a time.")
        return products
    def clean_unit(self):
        return self.cleaned_data.get("unit", "").strip()
    def clean(self):
        cleaned=super().clean()
        if not cleaned.get("category") and not cleaned.get("unit"):
            self.add_error(None,"Choose a category or unit change to apply.")
        return cleaned

class LocationForm(forms.ModelForm):
    class Meta:
        model = StockLocation
        fields = ("name", "code")
    def clean_code(self):
        value = self.cleaned_data["code"].upper().strip()
        if not re.fullmatch(r"[A-Z0-9]{1,24}", value):
            raise forms.ValidationError("Use letters and numbers only.")
        return value
