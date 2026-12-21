# Decision 0022: Migrate unfulfilled sales orders as drafts

## Context

Businesses need a safe way to bring open sales orders from a previous StockSystem workspace into a new one. Importing an order as immediately open would reserve stock without a manager checking current availability. Historical dispatches are also incomplete for older records: some dispatch requests have no order link or durable line details, so an export cannot prove that an individual order was never fulfilled.

## Decision

- Accept only the current StockSystem commercial order CSV, bounded to 5 MB and 5,000 rows.
- Match the customer, location, product code, product unit, and source product-unit history exactly within the destination workspace. Do not fuzzy-merge records.
- Preserve order creation time, line description, quantity, and saved price amount. Saved amounts have no assigned currency or tax meaning. Source quote relationships are not reconstructed.
- Count and show known completed/cancelled orders and orders with dispatched or ambiguous fulfillment as excluded. Unknown statuses and malformed otherwise-eligible records block the batch.
- Export both per-line dispatched quantity and fulfillment-history completeness. A source order can be eligible only when dispatched quantity is explicitly zero and its history is complete. Any unlinked legacy dispatch request makes fulfillment history incomplete for the source workspace because it cannot be attributed safely to one order.
- Commit eligible orders atomically as a new imported-draft status. Imports create no stock movements, reservations, invoices, returns, or messages. A manager must separately activate each draft; activation locks products and location balances, rechecks available stock, and creates reservations in one transaction.
- Require an explicit source-workspace key and authority confirmation. Retain tenant-scoped source order identities to prevent exact-file replay and overlap. Delete previews older than 30 days; keep completed source identities.

## Consequences

Migration does not silently promise inventory that may already have shipped. Managers must review each imported order and may need to receive or reconcile stock before activation. Workspaces with unlinked legacy dispatch requests must resolve those records outside this importer before migrating open orders. Importing sales orders remains one part of a broader migration; it does not recreate a full workspace or historical stock ledger.

## Validation

The migration has bounded CSV parsing, exact tenant-local matching, atomic commit/replay checks, draft-only operation tests, mixed-export exclusion tests, and a PostgreSQL concurrency test in which two imported orders compete for insufficient stock. Full SQLite/PostgreSQL suite evidence is recorded in docs/PROGRESS.md.
