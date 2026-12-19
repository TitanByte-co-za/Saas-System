import re
from django import forms
from .codes import validate_code
from .models import Category, StockLocation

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
    unit = forms.CharField(max_length=24)
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    def __init__(self, *args, organization, product, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.filter(organization=organization)
        if not self.is_bound:
            self.initial = {**self.initial, "category": product.category_id, "name": product.name,
                            "alternate_codes": "\n".join(product.codes.filter(is_primary=False).values_list("code", flat=True)),
                            "unit": product.unit, "description": product.description}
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

class LocationForm(forms.ModelForm):
    class Meta:
        model = StockLocation
        fields = ("name", "code")
    def clean_code(self):
        value = self.cleaned_data["code"].upper().strip()
        if not re.fullmatch(r"[A-Z0-9]{1,24}", value):
            raise forms.ValidationError("Use letters and numbers only.")
        return value
