from django.db import transaction

from accounts.models import Organization
from .models import OrganizationModule
from .registry import MODULES, dependent_modules


class ModuleConfigurationError(ValueError):
    pass


def _validate_code(code):
    try:
        return MODULES[code]
    except KeyError as exc:
        raise ModuleConfigurationError("That module is not in the supported registry.") from exc


def module_states(organization):
    """Return registry definitions annotated with effective persisted state.

    Legacy organizations have no rows and retain all currently shipped access:
    absent rows inherit each module's default enabled and entitled values.
    """
    overrides = {
        state.module_code: state
        for state in OrganizationModule.objects.filter(organization=organization, module_code__in=MODULES)
    }
    provisional = []
    for definition in MODULES.values():
        state = overrides.get(definition.code)
        entitled = state.is_entitled if state else definition.default_entitled
        configured = definition.core or (state.is_enabled if state else definition.default_enabled)
        provisional.append({
            "definition": definition,
            "dependency_names": tuple(MODULES[dependency].name for dependency in definition.dependencies),
            "enabled": bool(configured and entitled),
            "configured_enabled": bool(configured),
            "entitled": bool(entitled),
            "explicit": state is not None,
        })
    usable = {row["definition"].code for row in provisional if row["enabled"]}
    changed = True
    while changed:
        changed = False
        for row in provisional:
            code = row["definition"].code
            if code in usable and any(dep not in usable for dep in row["definition"].dependencies):
                usable.remove(code)
                changed = True
    for row in provisional:
        row["enabled"] = row["definition"].code in usable
    return provisional


def enabled_module_codes(organization):
    return {row["definition"].code for row in module_states(organization) if row["enabled"]}


def module_is_enabled(organization, code):
    definition = _validate_code(code)
    if definition.core:
        return True
    return code in enabled_module_codes(organization)


def _ensure_dependencies_enabled(organization, definition):
    enabled = enabled_module_codes(organization)
    missing = [MODULES[dependency].name for dependency in definition.dependencies if dependency not in enabled]
    if missing:
        raise ModuleConfigurationError(
            f"Enable required module(s) first: {', '.join(missing)}."
        )


@transaction.atomic
def set_module_enabled(*, organization, actor, code, enabled):
    """Change a module after serializing all org-level module state edits."""
    definition = _validate_code(code)
    if definition.core:
        raise ModuleConfigurationError("The core workspace module is always enabled.")
    if not isinstance(enabled, bool):
        raise ModuleConfigurationError("Choose whether the module should be enabled.")
    Organization.objects.select_for_update().get(pk=organization.pk)
    state, _ = OrganizationModule.objects.select_for_update().get_or_create(
        organization=organization,
        module_code=code,
        defaults={"is_enabled": definition.default_enabled, "is_entitled": definition.default_entitled},
    )
    if enabled:
        if not state.is_entitled:
            raise ModuleConfigurationError("This module is not currently included in the workspace entitlement.")
        _ensure_dependencies_enabled(organization, definition)
    else:
        dependents = [MODULES[item] for item in dependent_modules(code) if module_is_enabled(organization, item)]
        if dependents:
            names = ", ".join(item.name for item in dependents)
            raise ModuleConfigurationError(f"Disable dependent module(s) first: {names}.")
    state.is_enabled = enabled
    state.updated_by = actor
    state.save(update_fields=("is_enabled", "updated_by", "updated_at"))
    return state


@transaction.atomic
def set_module_entitlement(*, organization, code, entitled, actor=None):
    """Platform provisioning hook; no payment provider or billing action occurs."""
    definition = _validate_code(code)
    if definition.core:
        raise ModuleConfigurationError("Core workspace entitlement cannot be removed.")
    if not isinstance(entitled, bool):
        raise ModuleConfigurationError("Entitlement must be enabled or disabled.")
    Organization.objects.select_for_update().get(pk=organization.pk)
    state, _ = OrganizationModule.objects.select_for_update().get_or_create(
        organization=organization,
        module_code=code,
        defaults={"is_enabled": definition.default_enabled, "is_entitled": definition.default_entitled},
    )
    # Preserve the organization's activation preference when a plan removes
    # access. Effective state fails closed for the module and its dependents;
    # restoring an entitlement can therefore restore the prior selection.
    state.is_entitled = entitled
    if actor is not None:
        state.updated_by = actor
    state.save(update_fields=("is_enabled", "is_entitled", "updated_by", "updated_at"))
    return state
