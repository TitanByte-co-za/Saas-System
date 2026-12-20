import uuid
from decimal import Decimal, InvalidOperation
from django import forms
from django.db.models import F
from catalog.models import Product, StockLocation
from .models import Party, SalesOrder, SalesOrderLine

class PartyForm(forms.ModelForm):
    class Meta:
        model=Party
        fields=("name","email","phone")
    def __init__(self,*args,organization,kind,**kwargs):
        super().__init__(*args,**kwargs)
        self.organization=organization
        self.kind=kind
    def clean_name(self):
        name=self.cleaned_data["name"].strip()
        duplicates=Party.objects.filter(organization=self.organization,kind=self.kind,name__iexact=name)
        if self.instance.pk:
            duplicates=duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError("A record with this name, ignoring letter case, already exists in this workspace, including archived records.")
        return name
    def save(self,commit=True):
        party=super().save(commit=False)
        party.organization=self.organization
        party.kind=self.kind
        if commit:
            party.save()
            self.save_m2m()
        return party

class SalesOrderForm(forms.Form):
    customer=forms.ModelChoiceField(queryset=Party.objects.none())
    location=forms.ModelChoiceField(queryset=StockLocation.objects.none())
    product=forms.ModelChoiceField(queryset=Product.objects.none())
    quantity=forms.CharField(max_length=24)
    unit_price=forms.CharField(max_length=24)
    for _n in range(2,6):
        locals()[f"product_{_n}"]=forms.ModelChoiceField(queryset=Product.objects.none(),required=False,label=f"Product {_n}")
        locals()[f"quantity_{_n}"]=forms.CharField(max_length=24,required=False,label=f"Quantity {_n}")
        locals()[f"unit_price_{_n}"]=forms.CharField(max_length=24,required=False,label=f"Unit price {_n}")
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["customer"].queryset=Party.objects.filter(organization=organization,kind=Party.Kind.CUSTOMER,is_archived=False)
        self.fields["location"].queryset=StockLocation.objects.filter(organization=organization,is_active=True)
        self.fields["product"].queryset=Product.objects.filter(organization=organization,is_archived=False)
        for n in range(2,6): self.fields[f"product_{n}"].queryset=self.fields["product"].queryset
    def clean_quantity(self):
        return _decimal(self.cleaned_data["quantity"],max_places=3,positive=True)
    def clean_unit_price(self):
        return _decimal(self.cleaned_data["unit_price"],max_places=2,positive=False)
    def clean(self):
        cleaned=super().clean(); products=[]
        for n in range(1,6):
            suffix="" if n==1 else f"_{n}"
            product=cleaned.get("product"+suffix); q=cleaned.get("quantity"+suffix); price=cleaned.get("unit_price"+suffix)
            if not product:
                if q or price: self.add_error("product"+suffix,"Choose a product for this line.")
                continue
            try: q=_decimal(q,max_places=3,positive=True); price=_decimal(price,max_places=2,positive=False)
            except forms.ValidationError as exc: self.add_error("quantity"+suffix,str(exc)); continue
            products.append((product.pk,q,price))
        if len({line[0] for line in products})!=len(products): self.add_error(None,"Each product can appear only once per order.")
        if products: cleaned["lines"]=products
        elif not self.errors: self.add_error(None,"Add at least one product line.")
        return cleaned

class QuoteForm(forms.Form):
    customer=forms.ModelChoiceField(queryset=Party.objects.none())
    product=forms.ModelChoiceField(queryset=Product.objects.none())
    quantity=forms.CharField(max_length=24)
    unit_price=forms.CharField(max_length=24)
    for _n in range(2,6):
        locals()[f"product_{_n}"]=forms.ModelChoiceField(queryset=Product.objects.none(),required=False,label=f"Product {_n}")
        locals()[f"quantity_{_n}"]=forms.CharField(max_length=24,required=False,label=f"Quantity {_n}")
        locals()[f"unit_price_{_n}"]=forms.CharField(max_length=24,required=False,label=f"Unit price {_n}")
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["customer"].queryset=Party.objects.filter(organization=organization,kind=Party.Kind.CUSTOMER,is_archived=False)
        self.fields["product"].queryset=Product.objects.filter(organization=organization,is_archived=False)
        for n in range(2,6): self.fields[f"product_{n}"].queryset=self.fields["product"].queryset
    def clean(self):
        cleaned=super().clean(); lines=[]
        for n in range(1,6):
            suffix="" if n==1 else f"_{n}"
            product=cleaned.get("product"+suffix); q=cleaned.get("quantity"+suffix); price=cleaned.get("unit_price"+suffix)
            if not product:
                if q or price: self.add_error("product"+suffix,"Choose a product for this line.")
                continue
            try: q=_decimal(q,max_places=3,positive=True); price=_decimal(price,max_places=2,positive=False)
            except forms.ValidationError as exc: self.add_error("quantity"+suffix,str(exc)); continue
            lines.append((product.pk,q,price))
        if len({line[0] for line in lines})!=len(lines): self.add_error(None,"Each product can appear only once per quote.")
        if lines: cleaned["lines"]=lines
        elif not self.errors: self.add_error(None,"Add at least one product line.")
        return cleaned

class QuoteConvertForm(forms.Form):
    location=forms.ModelChoiceField(queryset=StockLocation.objects.none())
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["location"].queryset=StockLocation.objects.filter(organization=organization,is_active=True)

class PurchaseOrderForm(forms.Form):
    suggestion_token=forms.CharField(max_length=1000,required=False,widget=forms.HiddenInput)
    copy_from=forms.IntegerField(required=False,widget=forms.HiddenInput)
    supplier=forms.ModelChoiceField(queryset=Party.objects.none())
    location=forms.ModelChoiceField(queryset=StockLocation.objects.none())
    product=forms.ModelChoiceField(queryset=Product.objects.none())
    quantity=forms.CharField(max_length=24)
    for _n in range(2,6):
        locals()[f"product_{_n}"]=forms.ModelChoiceField(queryset=Product.objects.none(),required=False,label=f"Product {_n}")
        locals()[f"quantity_{_n}"]=forms.CharField(max_length=24,required=False,label=f"Quantity {_n}")
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.organization=organization
        self.fields["supplier"].queryset=Party.objects.filter(organization=organization,kind=Party.Kind.SUPPLIER,is_archived=False)
        self.fields["location"].queryset=StockLocation.objects.filter(organization=organization,is_active=True)
        self.fields["product"].queryset=Product.objects.filter(organization=organization,is_archived=False)
        for n in range(2,6): self.fields[f"product_{n}"].queryset=self.fields["product"].queryset
    def clean(self):
        cleaned=super().clean(); lines=[]
        for n in range(1,6):
            suffix="" if n==1 else f"_{n}"
            product=cleaned.get("product"+suffix); quantity=cleaned.get("quantity"+suffix)
            if not product:
                if quantity: self.add_error("product"+suffix,"Choose a product for this line.")
                continue
            try: quantity=_decimal(quantity,max_places=3,positive=True)
            except forms.ValidationError as exc: self.add_error("quantity"+suffix,str(exc)); continue
            lines.append((product.pk,quantity))
        if len({line[0] for line in lines})!=len(lines): self.add_error(None,"Each product can appear only once per purchase order.")
        if cleaned.get("suggestion_token"):
            from .services import CommerceError, load_reorder_suggestions
            try:
                snapshots=load_reorder_suggestions(cleaned["suggestion_token"],self.organization)
            except CommerceError as exc:
                self.add_error(None,str(exc))
            else:
                if cleaned.get("location") and cleaned["location"].pk!=snapshots[0]["location"]:
                    self.add_error("location","The assisted reorder suggestion is for another location.")
                if any(not any(product_id==snapshot["product"] and quantity==snapshot["quantity"] for product_id,quantity in lines) for snapshot in snapshots):
                    self.add_error(None,"Keep every suggested product and quantity, or start a regular purchase order without these suggestions.")
        if lines: cleaned["lines"]=lines
        elif not self.errors: self.add_error(None,"Add at least one product line.")
        return cleaned

class ProductSupplierPreferenceForm(forms.Form):
    preferred_supplier=forms.ModelChoiceField(queryset=Party.objects.none(),required=False,
        help_text="Used to preselect a supplier when creating a draft from a replenishment suggestion.")
    def __init__(self,*args,organization,product=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["preferred_supplier"].queryset=Party.objects.filter(organization=organization,kind=Party.Kind.SUPPLIER,is_archived=False)
        if not self.is_bound and product:
            self.initial["preferred_supplier"]=getattr(getattr(product,"supplier_preference",None),"supplier_id",None)

class ProductSupplierCodeForm(forms.Form):
    supplier=forms.ModelChoiceField(queryset=Party.objects.none())
    code=forms.CharField(max_length=64,label="Supplier's product code",
        help_text="This exact code is used only when scanning a purchase order from the selected supplier.")
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["supplier"].queryset=Party.objects.filter(organization=organization,kind=Party.Kind.SUPPLIER,is_archived=False)
    def clean_code(self):
        from catalog.codes import validate_code
        try:
            return validate_code(self.cleaned_data["code"])
        except ValueError as error:
            raise forms.ValidationError(str(error)) from error

class PartyImportUploadForm(forms.Form):
    file=forms.FileField(label="Customer or supplier CSV",help_text="Use a CSV downloaded from a StockSystem directory or a CSV with name, email, phone, and status columns.")
    def clean_file(self):
        uploaded=self.cleaned_data["file"]
        if not uploaded.name.lower().endswith(".csv"):
            raise forms.ValidationError("Upload a .csv file.")
        return uploaded

class ReceiveForm(forms.Form):
    quantity=forms.CharField(max_length=24)
    idempotency_key=forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        if not self.is_bound: self.initial["idempotency_key"]=uuid.uuid4()
    def clean_quantity(self): return _decimal(self.cleaned_data["quantity"],max_places=3,positive=True)

class DispatchForm(forms.Form):
    quantity=forms.CharField(max_length=24)
    idempotency_key=forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        if not self.is_bound: self.initial["idempotency_key"]=uuid.uuid4()
    def clean_quantity(self): return _decimal(self.cleaned_data["quantity"],max_places=3,positive=True)


class BulkLineQuantityForm(forms.Form):
    idempotency_key=forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self,*args,items,**kwargs):
        super().__init__(*args,**kwargs)
        self.items={int(item[0]):(item[1],item[2]) for item in items}
        for line_id,(label,remaining) in self.items.items():
            self.fields[f"quantity_{line_id}"]=forms.CharField(
                max_length=24,required=False,label=label,
                help_text=f"Up to {remaining} remaining.",
            )
        if not self.is_bound:
            self.initial["idempotency_key"]=uuid.uuid4()
    def clean(self):
        cleaned=super().clean(); quantities={}
        for line_id,(_,remaining) in self.items.items():
            field_name=f"quantity_{line_id}"
            raw=cleaned.get(field_name)
            if raw in (None,""): continue
            try: quantity=_decimal(raw,max_places=3,positive=True)
            except forms.ValidationError as exc:
                self.add_error(field_name,str(exc)); continue
            if quantity>remaining:
                self.add_error(field_name,"Quantity cannot exceed the remaining amount.")
                continue
            quantities[line_id]=quantity
        if not quantities and not self.errors:
            self.add_error(None,"Enter a quantity for at least one line.")
        cleaned["quantities"]=quantities
        return cleaned

def _decimal(raw,*,max_places,positive):
    try: value=Decimal(raw)
    except (InvalidOperation,TypeError): raise forms.ValidationError("Enter a valid number.")
    maximum=Decimal("999999999999999.999") if max_places==3 else Decimal("9999999999999999.99")
    if not value.is_finite() or (value<=0 if positive else value<0) or value.as_tuple().exponent < -max_places or value>maximum:
        raise forms.ValidationError("Enter a valid positive amount with no excess decimal places.")
    return value

class SalesReturnForm(forms.Form):
    order=forms.ModelChoiceField(queryset=SalesOrder.objects.none())
    order_line=forms.ModelChoiceField(queryset=SalesOrderLine.objects.none(),label="Dispatched product")
    quantity=forms.CharField(max_length=24)
    reason=forms.CharField(max_length=240)
    idempotency_key=forms.UUIDField(widget=forms.HiddenInput)
    def __init__(self,*args,organization,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["order"].queryset=SalesOrder.objects.filter(organization=organization,stock_reservations__quantity_fulfilled__gt=0).distinct()
        self.fields["order_line"].queryset=SalesOrderLine.objects.none()
        selected=(self.data.get("order") if self.is_bound else self.initial.get("order"))
        if selected:
            self.fields["order_line"].queryset=SalesOrderLine.objects.filter(order__organization=organization,order_id=selected,order__stock_reservations__quantity_fulfilled__gt=0,order__stock_reservations__product_id=F("product_id")).distinct().select_related("product")
            self.fields["order_line"].label_from_instance=lambda line: f"{line.product.name} — ordered {line.quantity}"
        if not self.is_bound:
            self.initial["idempotency_key"]=uuid.uuid4()
    def clean_quantity(self):
        return _decimal(self.cleaned_data["quantity"],max_places=3,positive=True)
    def clean(self):
        cleaned=super().clean()
        order=cleaned.get("order"); line=cleaned.get("order_line")
        if order and line and line.order_id!=order.pk:
            self.add_error("order_line","Choose a dispatched product from this order.")
        return cleaned

class SalesReturnReviewForm(forms.Form):
    restock_quantity=forms.CharField(max_length=24,help_text="Enter the inspected quantity fit to return to sellable stock. Enter zero for damaged or non-resellable goods.")
    def clean_restock_quantity(self):
        value=_decimal(self.cleaned_data["restock_quantity"],max_places=3,positive=False)
        return value
