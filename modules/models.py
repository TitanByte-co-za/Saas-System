from django.conf import settings
from django.db import models

from accounts.models import Organization


class OrganizationModule(models.Model):
    """An explicit workspace override; missing rows inherit safe registry defaults.

    `is_entitled` is provider-neutral access state for future plans/trials/manual
    grants. No payment or subscription provider is implied or activated here.
    """

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="module_states")
    module_code = models.CharField(max_length=32)
    is_enabled = models.BooleanField(default=True)
    is_entitled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="organization_module_changes")

    class Meta:
        constraints = [models.UniqueConstraint(fields=("organization", "module_code"), name="unique_org_module_state")]

    def __str__(self):
        return f"{self.organization} · {self.module_code}"
