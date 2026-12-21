from django import forms

class ImportUploadForm(forms.Form):
    file = forms.FileField()
    source_product_name = forms.CharField(max_length=200, required=False, label="Product name column")
    source_category = forms.CharField(max_length=200, required=False, label="Category column")
    source_stock_code = forms.CharField(max_length=200, required=False, label="Primary stock code column")
    source_alternate_codes = forms.CharField(max_length=200, required=False, label="Alternate codes column")
    source_supplier_codes = forms.CharField(max_length=200, required=False, label="Supplier codes column")
    source_unit = forms.CharField(max_length=200, required=False, label="Unit column")
    source_description = forms.CharField(max_length=200, required=False, label="Description column")
    source_is_archived = forms.CharField(max_length=200, required=False, label="Archived status column")
    source_location_code = forms.CharField(max_length=200, required=False, label="Location code column")
    source_quantity = forms.CharField(max_length=200, required=False, label="Opening quantity column")


class ImportRowCorrectionForm(forms.Form):
    product_name = forms.CharField(max_length=200)
    category = forms.CharField(max_length=100)
    stock_code = forms.CharField(max_length=64, required=False)
    alternate_codes = forms.CharField(max_length=4000, required=False, help_text="Separate multiple codes with |, semicolon or a new line.", widget=forms.Textarea(attrs={"rows": 2}))
    supplier_codes = forms.CharField(max_length=4000, required=False, help_text='Optional JSON array: [{"supplier":"Supplier name","code":"SUP-123"}]. Suppliers must already exist and be active in this workspace.', widget=forms.Textarea(attrs={"rows": 3}))
    unit = forms.CharField(max_length=24, required=False, initial="each")
    description = forms.CharField(max_length=10000, required=False, widget=forms.Textarea(attrs={"rows": 3}))
    is_archived = forms.ChoiceField(choices=(("", "Choose active or archived"), ("false", "Active"), ("true", "Archived")))
    location_code = forms.CharField(max_length=24, required=False)
    quantity = forms.CharField(max_length=24, required=False, initial="0", help_text="Opening quantity. A positive amount needs an active location.")


class QuoteHistoryImportUploadForm(forms.Form):
    file = forms.FileField(label="StockSystem quotation export CSV")
    source_workspace_key = forms.CharField(
        max_length=128,
        min_length=2,
        label="Stable source workspace key",
        help_text="A stable identifier you choose for this source workspace, such as legacy-main-2026. Reuse it for later imports from the same source.",
        widget=forms.TextInput(attrs={"maxlength": 128, "autocomplete": "off"}),
    )


class QuoteHistoryImportConfirmForm(forms.Form):
    confirm_source = forms.BooleanField(
        required=True,
        label="I am authorized to migrate this quotation export from the source workspace named above.",
    )


class SalesOrderImportUploadForm(forms.Form):
    file = forms.FileField(label="StockSystem sales-order export CSV")
    source_workspace_key = forms.CharField(
        max_length=128, min_length=2, label="Stable source workspace key",
        help_text="Reuse the same key for future exports from this source workspace.",
        widget=forms.TextInput(attrs={"maxlength": 128, "autocomplete": "off"}),
    )


class SalesOrderImportConfirmForm(forms.Form):
    confirm_source = forms.BooleanField(
        required=True,
        label="I am authorized to migrate this sales-order export from the named source workspace.",
    )
