"""Stable, provider-neutral definitions for the currently shipped modules."""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class ModuleDefinition:
    code: str
    name: str
    description: str
    dependencies: tuple[str, ...] = ()
    core: bool = False
    default_enabled: bool = True
    default_entitled: bool = True


_DEFINITIONS = (
    ModuleDefinition("core", "Core workspace", "Accounts, workspace administration, and shared navigation.", core=True),
    ModuleDefinition("catalog", "Product catalogue", "Products, identifiers, categories, and stock locations.", ("core",)),
    ModuleDefinition("inventory", "Inventory operations", "Movements, balances, stocktakes, and replenishment.", ("catalog",)),
    ModuleDefinition("parties", "Customers and suppliers", "Business contacts and supplier product references.", ("core",)),
    ModuleDefinition("sales", "Sales workflows", "Customer enquiries, quotations, orders, dispatches, and customer returns.", ("catalog", "inventory", "parties")),
    ModuleDefinition("purchasing", "Purchasing workflows", "Purchase orders, receipts, and supplier returns.", ("catalog", "inventory", "parties")),
    ModuleDefinition("imports", "Migration and imports", "Product, directory, and draft purchase-order migration.", ("catalog", "inventory", "parties")),
    ModuleDefinition("reports", "Operational reports", "Inventory and commerce activity reports.", ("inventory",)),
    ModuleDefinition("communications", "Customer and supplier communications", "Reviewed, auditable outbound messages and delivery history.", ("parties",)),
)

MODULES = MappingProxyType({definition.code: definition for definition in _DEFINITIONS})

if len(MODULES) != len(_DEFINITIONS):
    raise RuntimeError("Module codes must be unique")
for definition in MODULES.values():
    missing = set(definition.dependencies) - set(MODULES)
    if missing:
        raise RuntimeError(f"Module {definition.code} has unknown dependencies: {sorted(missing)}")


def dependent_modules(code):
    """Return direct registry dependents; callers can recurse for transitive ones."""
    return tuple(item.code for item in MODULES.values() if code in item.dependencies)
