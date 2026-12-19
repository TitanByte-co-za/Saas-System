from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.models import User
from .models import Organization, Membership

class SignupForm(forms.Form):
    name = forms.CharField(max_length=160, label="Your name")
    # The built-in Django User model stores this value in username (150 chars).
    email = forms.EmailField(max_length=150)
    organization = forms.CharField(max_length=160, label="Business name")
    password = forms.CharField(widget=forms.PasswordInput, strip=False)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(username__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        password_validation.validate_password(password)
        return password

class OrganizationForm(forms.ModelForm):
    class Meta:
        model = Organization
        fields = ("name",)

class MemberAddForm(forms.Form):
    email = forms.EmailField(max_length=150)
    role = forms.ChoiceField(choices=())
    def __init__(self, *args, actor_role, **kwargs):
        super().__init__(*args, **kwargs)
        roles = [Membership.Role.MANAGER, Membership.Role.STAFF, Membership.Role.READ_ONLY]
        if actor_role == Membership.Role.OWNER:
            roles.append(Membership.Role.ADMIN)
        self.fields["role"].choices = [(role, Membership.Role(role).label) for role in roles]
    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

class InvitationAcceptanceForm(forms.Form):
    name=forms.CharField(max_length=150,label="Your name")
    password=forms.CharField(widget=forms.PasswordInput,strip=False)
    def clean_password(self):
        password=self.cleaned_data["password"]
        password_validation.validate_password(password)
        return password
