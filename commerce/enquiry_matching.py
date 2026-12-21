"""Conservative, tenant-scoped product identification for free-text enquiries.

Only exact workspace or supplier product codes are resolved automatically. Names
and approximate spellings are intentionally left for a person to review.
"""
import re
from decimal import Decimal, InvalidOperation

from catalog.models import ProductCode
from inventory.services import stock_availability_queryset

from .models import SalesEnquiry, SupplierProductCode

_TOKEN_RE = re.compile(r"(?<![A-Z0-9])([A-Z0-9][A-Z0-9._/-]{0,63})(?![A-Z0-9])", re.IGNORECASE)
_QUANTITY_BEFORE_RE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d{1,3})?)\s*(?:(?:x|units?|pcs?|pieces?)(?:\s+of)?|of)\s*$", re.IGNORECASE
)
_QUANTITY_AFTER_RE = re.compile(r"^\s*(?:x\s*|qty\s*[:=]\s*|quantity\s*[:=]\s*)(\d+(?:\.\d{1,3})?)\b", re.IGNORECASE)


def _explicit_quantities(text, code):
    """Return only quantities explicitly written next to one exact code."""
    found = []
    code_pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])", re.IGNORECASE)
    for match in code_pattern.finditer(text):
        before = text[max(0, match.start() - 48):match.start()]
        after = text[match.end():match.end() + 32]
        quantity_match = _QUANTITY_BEFORE_RE.search(before) or _QUANTITY_AFTER_RE.search(after)
        if not quantity_match:
            continue
        try:
            quantity = Decimal(quantity_match.group(1))
        except (InvalidOperation, ValueError):
            continue
        if quantity.is_finite() and quantity > 0:
            found.append(quantity)
    return found


def assess_sales_enquiry(*, organization, enquiry):
    """Return exact-code candidates and current availability, never a commitment.

    The result can help prepare a quote. It does not reserve stock, select a
    supplier, infer a price, contact anyone, or change the enquiry.
    """
    if enquiry.organization_id != organization.pk:
        raise ValueError("Enquiry is unavailable in this workspace.")
    text = f"{enquiry.subject}\n{enquiry.details}"[:5180]
    tokens = []
    for match in _TOKEN_RE.finditer(text):
        token = match.group(1).upper()
        # Include both the exact punctuation token and a sentence-final trim:
        # product codes may contain separators, while ordinary prose often
        # places a period or comma immediately after a code.
        for candidate in (token, token.rstrip("._/-")):
            if candidate and candidate not in tokens:
                tokens.append(candidate)
            if len(tokens) >= 160:
                break
        if len(tokens) >= 160:
            break
    if not tokens:
        return []

    references = {}
    for code in ProductCode.objects.filter(
        organization=organization, product__organization=organization,
        product__is_archived=False, code__in=tokens,
    ).select_related("product").prefetch_related("product__codes").order_by("code", "product_id"):
        references.setdefault(code.product_id, {"product": code.product, "codes": set()})["codes"].add((code.code, "workspace code"))
    for code in SupplierProductCode.objects.filter(
        organization=organization, supplier__organization=organization,
        product__organization=organization, supplier__kind="supplier", supplier__is_archived=False,
        product__is_archived=False, code__in=tokens,
    ).select_related("product", "supplier").prefetch_related("product__codes").order_by("code", "supplier_id", "product_id"):
        references.setdefault(code.product_id, {"product": code.product, "codes": set()})["codes"].add(
            (code.code, f"{code.supplier.name} reference")
        )
    if not references:
        return []

    product_ids = set(references)
    balances = {}
    for balance in stock_availability_queryset(organization).filter(
        product__organization=organization, product__is_archived=False,
        location__organization=organization, location__is_active=True, product_id__in=product_ids,
    ).select_related("location").order_by("product_id", "location__name", "location_id"):
        balances.setdefault(balance.product_id, []).append({
            "location": balance.location,
            "on_hand": balance.on_hand,
            "reserved": balance.reserved,
            "available": balance.available,
        })

    results = []
    for product_id, reference in references.items():
        codes = sorted(reference["codes"])
        quantities = []
        for code, _kind in codes:
            quantities.extend(_explicit_quantities(text, code))
        unique_quantities = set(quantities)
        requested = next(iter(unique_quantities)) if len(unique_quantities) == 1 else None
        locations = balances.get(product_id, [])
        available_total = sum((row["available"] for row in locations), Decimal("0.000"))
        single_location_can_fulfill = requested is not None and any(
            row["available"] >= requested for row in locations
        )
        results.append({
            "product": reference["product"],
            "codes": codes,
            "locations": locations,
            "requested_quantity": requested,
            "quantity_ambiguous": len(unique_quantities) > 1,
            "available_total": available_total,
            "shortage": requested is not None and requested > available_total,
            "single_location_can_fulfill": single_location_can_fulfill,
            "stock_spread_across_locations": requested is not None and requested <= available_total and not single_location_can_fulfill,
        })
    return sorted(results, key=lambda result: (result["product"].name.casefold(), result["product"].pk))
