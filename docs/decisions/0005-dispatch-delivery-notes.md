# ADR 0005: Durable delivery notes from stock dispatches

## Status

Accepted, implemented and verified in the local development/test environment; not deployed.

## Context

Sales orders could be partially dispatched through the stock ledger, but the application did not retain a document describing the exact quantities that left on each dispatch. The printed picking list is a live worksheet and must not be treated as proof of a recorded dispatch.

## Decision

A successful `dispatch_order` transaction creates one tenant-scoped dispatch request and one durable line per dispatched order line in the same database transaction as reservation consumption and the stock issue. Each line links its stock transaction and stores the actual dispatched quantity plus the order description and primary stock code as they were at dispatch. The header stores the customer and location labels as they were at dispatch. The existing idempotency key and payload fingerprint remain the identity of a dispatch; replaying the same payload returns the existing dispatch and does not create duplicate lines.

Active workspace members can view and print a delivery note only through a tenant-scoped sales-order route. The document displays the recorded dispatch contents and explicitly excludes price, tax, and payment information. It does not send a message or change stock. Old dispatch requests have no line detail and are not backfilled because their fingerprints cannot reliably reconstruct dispatched product quantities.

## Consequences

- Warehouse staff get a printable, durable document for the exact partial or full dispatch they recorded.
- A failed dispatch rolls back its note and lines with the inventory transaction.
- Existing dispatch idempotency and stock reservation rules remain authoritative.
- `DispatchRequest` may have no linked order for legacy records; new service-created dispatch requests always do.
- Delivery note export and configurable legal document numbering remain open work.
