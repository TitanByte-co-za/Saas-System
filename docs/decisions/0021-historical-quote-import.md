# Historical quotation import

## Decision

Provide a provider-neutral, staged CSV migration for saved StockSystem quotations. An owner, administrator, or manager previews the export, checks every record, and confirms they are authorized to import from an explicit stable source-workspace key. The importer preserves recognized draft, sent, accepted, and declined statuses and the source creation time. It creates a local quote snapshot but never sends a message, reserves stock, changes stock, or creates a sales order.

## Identity and safety

A source quote is identified by `(destination organization, normalized source workspace key, source quote ID)`. Completed source identities are protected by a database uniqueness constraint. The organization row serializes commits, and both source-ID overlap and exact-file replay are checked before any quote is created. All document creation, identity records, and batch completion happen in one database transaction.

Customer matching requires exactly one active same-tenant customer with the exported name. Product matching requires an exact code mapping to one active same-tenant product and an exactly matching unit. The export marks a line's unit historically verified only when that product's `updated_at` is no later than the quote creation time. Edited products are rejected because the quote line does not preserve a unit snapshot, so historical quantity units cannot otherwise be proven. Product description, quantity, price amount, status and source creation time are retained.

## Known export limits

The export contains no historical contact name, email, phone, consent, currency, tax, or full customer snapshot. The importer preserves the exported party name as the quote's customer-name snapshot and leaves contact snapshots blank. It preserves price amounts without assigning currency or tax meaning. Source enquiry IDs are retained as text in import provenance only; they are not linked to destination enquiries. Accepted imported quotes remain accepted and can later be manually converted through the existing quote workflow; migration itself does not convert them.

## Operational handling

Uploads are capped at 5 MB and 5,000 CSV rows. Preview batches older than 30 days can be removed with `python manage.py expire_quote_history_previews`; the command deletes only `preview` batches and retains completed batches referenced by imported source records. External communications, customer consent, source workspace key selection, and data access authorization remain the operator's responsibility.
