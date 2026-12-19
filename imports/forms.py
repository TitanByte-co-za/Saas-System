from django import forms

class ImportUploadForm(forms.Form):
    file = forms.FileField()
