from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.template import loader
import logging
from .models import Organization, Membership

recovery_logger = logging.getLogger("accounts.password_recovery")


class AccountPasswordResetForm(PasswordResetForm):
    """Send reset mail without exposing recipient/backend errors to callers."""
    def send_mail(self, subject_template_name, email_template_name, context,
                  from_email, to_email, html_email_template_name=None):
        subject = "".join(loader.render_to_string(subject_template_name, context).splitlines())
        body = loader.render_to_string(email_template_name, context)
        message = EmailMultiAlternatives(subject, body, from_email, [to_email])
        if html_email_template_name is not None:
            html = loader.render_to_string(html_email_template_name, context)
            message.attach_alternative(html, "text/html")
        try:
            sent = message.send()
            if sent != 1:
                raise RuntimeError("Password reset message was not accepted by the configured backend.")
        except Exception as error:
            recovery_logger.error("Password reset email dispatch failed (%s)", type(error).__name__)

class SignupForm(forms.Form):
    name = forms.CharField(max_length=150, label="Your name")
    # The built-in Django User model stores this value in username (150 chars).
    email = forms.EmailField(max_length=150)
    organization = forms.CharField(max_length=160, label="Business name")
    # Bound validation/hash work for unauthenticated signup requests while
    # retaining room for strong passphrases.
    password = forms.CharField(widget=forms.PasswordInput, strip=False, max_length=256)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(username__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        password_validation.validate_password(password)
        return password

class VerifiedSignupForm(SignupForm):
    """Signup request form that defers duplicate-account handling generically."""
    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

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
