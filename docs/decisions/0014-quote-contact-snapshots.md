# Decision 0014: Snapshot quote recipient details

## Status

Accepted for the current quote workflow.

## Context

Customer enquiries capture contact details that can differ from the customer directory. Before this change, converting an enquiry to a quote linked the customer but the printable document read contact details directly from the mutable customer record. That dropped enquiry-specific contact facts from the quote and allowed later customer-directory edits to alter the apparent recipient details on an existing quote.

## Decision

When a quote is created, save the customer name plus contact name, email, and phone as quote snapshots. For enquiry conversion, use nonblank enquiry contact values and fall back independently to the tenant-scoped customer directory fields. For ordinary quotes, snapshot the directory values at creation. Printable quotes display the snapshots; legacy rows may use the customer record as a fallback where no snapshot exists.

Keep enquiry free-text inside the workspace enquiry. Do not automatically copy it into the customer-facing quote document. The conversion continues to require an active customer in the same organization and remains one-to-one, atomic, and human reviewed. It does not send an email or reserve stock.

## Consequences

- Subsequent customer-directory edits do not silently change recipient details on new quotes.
- Existing enquiry-specific contact values survive quote creation and appear on the printable quote.
- Contact information is duplicated into quote records, so an owner-approved retention/deletion policy is still required; this change makes no legal-retention claim.
- Old quotes created before the snapshot fields cannot recover enquiry contact details that were not previously stored on those quotes.
