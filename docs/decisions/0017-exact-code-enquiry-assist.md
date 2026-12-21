# Decision 0017: conservative enquiry product identification

## Context

Customer enquiries can include catalogue codes, aliases, or supplier item references in free text. Requiring staff to copy those identifiers into a quote is unnecessary repeat work. Fuzzy product-name interpretation or guessed prices could also misidentify stock or create an unsupported commercial claim.

## Decision

On an authenticated enquiry detail page, identify only exact, active, tenant-owned catalogue codes and exact active supplier-specific product references. Display the matched product, the matched reference, an explicitly stated nearby quantity when unambiguous, and current available balance by active location. Mark a shortage only when an explicit quantity exceeds the currently calculated available balance. A user may prepare a quote line from the match; the product and an unambiguous explicit quantity are prefilled, while the user must provide the price.

The check is advisory. It does not reserve stock, use unverified supplier availability, infer a price, contact anyone, or create a quote. Ambiguous quantities are left for review. Product names and fuzzy/approximate references are not automatically resolved.

## Consequences

This deterministic workflow avoids a paid AI dependency while saving staff from repeating an exact product reference. It does not interpret arbitrary natural-language requests or perform demand forecasting. Supplier item references can map to more than one product across suppliers; all exact candidates are shown instead of silently choosing one. Current stock can change after display, so normal server-side quote/order checks remain authoritative.
