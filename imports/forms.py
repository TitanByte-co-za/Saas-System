from django import forms

class ImportUploadForm(forms.Form):
    file = forms.FileField()


class ImportRowCorrectionForm(forms.Form):
    product_name = forms.CharField(max_length=200)
    category = forms.CharField(max_length=100)
    stock_code = forms.CharField(max_length=64, required=False)
    alternate_codes = forms.CharField(max_length=4000, required=False, help_text="Separate multiple codes with |, semicolon or a new line.", widget=forms.Textarea(attrs={"rows": 2}))
    unit = forms.CharField(max_length=24, required=False, initial="each")
    description = forms.CharField(max_length=10000, required=False, widget=forms.Textarea(attrs={"rows": 3}))
    is_archived = forms.ChoiceField(choices=(("", "Choose active or archived"), ("false", "Active"), ("true", "Archived")))
    location_code = forms.CharField(max_length=24, required=False)
    quantity = forms.CharField(max_length=24, required=False, initial="0", help_text="Opening quantity. A positive amount needs an active location.")
