# Architecture and first-slice contracts

## Application shape

The app is a provisional Django modular monolith. A single relational database is the source of truth. Browser actions use authenticated Django sessions, CSRF-protected forms, server-side role checks, and organization-scoped querysets. Templates are server rendered; styling is functional and provisional until SHA-LIA supplies approved designs. No public API, background queue, billing provider, or external service is connected.

Hosted databases are PostgreSQL. SQLite is supported for local development and fast tests, but it is not used to claim row-lock or concurrent stock guarantees. PostgreSQL row locks plus tenant-scoped unique constraints protect stock updates and generated code allocation.

## Current module boundaries

| Module | Responsibility | Current limits |
| --- | --- | --- |
| `accounts` | Users, organizations, memberships, roles, active organization context | Self-service signup is local-development only; owners/admins can manage existing accounts and create one-time expiring invitation links. Links are shared manually; no email delivery or password reset. Login failure throttling uses hashed identifiers in the database |
| `catalog` | Categories, stable products, unified primary/alternate identifiers, locations | One unit per product; tenant-safe bulk category/unit edits and printable QR labels are available; variants remain absent; preferred supplier and supplier-specific code relations are owned by commerce |
| `inventory` | Per-location balance projection, transaction header, append-only signed movements, reservations, stocktakes, threshold-based reorder rules and persistent in-app reorder alert episodes | Receive, issue, adjust and transfer by product selection, exact keyboard scanner code, or browser-native camera scanner where supported; guided single-location bulk-entry and offline-friendly CSV count worksheets, keyboard/camera scanner lookup for count fields, stale-count restart using locked balance snapshots and per-product movement watermarks, ledger reconciliation, and live advisory replenishment; worksheet uploads are stocktake-bound, bounded, duplicate-checked, atomic, stale-snapshot protected, and reject overwriting counts changed after worksheet download; alerts reconcile on dashboard/reorder visits, with no scheduler, email/push, QR generation or returns inside inventory |
| `imports` | Staged product/opening-stock preview, validation, correction, commit, tenant export | CSV/XLSX with automatic header aliases plus optional exact source-column mapping; row edits revalidate the whole preview; max 5 MB/500 rows; exact existing primary/alternate-code matches can be explicitly linked for opening-stock ledger receipts without changing product details/codes, with a separate opt-in to also add reviewed supplier references; by default existing-product reuse still ignores supplier references; references round-trip through a bounded JSON column when matching active suppliers already exist; fuzzy/name-only matching, broad duplicate merge and stock reconciliation remain absent |
| `commerce` | Tenant-scoped customer/supplier records and staged directory imports, product preferred-supplier links and supplier-specific product codes, quotes, sales orders, purchase orders, reservations, goods receipts, inspected customer returns, and live operations reporting | Supplier codes are unique per tenant/supplier and resolve before global codes only inside that supplier's PO receiving scan; dispatch, stock movement and count scanners remain global-only. Customer/supplier soft-archive CRUD plus tenant-scoped search, pagination and CSV directory import/export including archived rows; pending import contact data can be explicitly discarded, expires after 30 days, and is cleared after commit; `purge_expired_party_imports` clears expired staged rows; preferred active suppliers can prefill assisted draft POs; sales/PO lines snapshot descriptions; order-level bulk dispatch/receipt with keyboard/camera code lookup to focus an open line (lookup does not mutate stock), tenant CSV operations report including products with stock and no issue in the selected period, saved sales dispatch, unlinked issues and movement net quantities grouped by current product unit, and approved inbound quantities grouped by current product unit, and streamed CSV export for quotes, sales orders, delivery notes, purchase orders and customer returns; commercial export iterators are chunked and retain documents without lines; order confirmations, picking lists, delivery notes, purchase orders and quotes have browser print/save-as-PDF documents; purchase orders show the matching supplier's own code beside TitanByte's code; quote/order saved prices have no configured currency or tax, and POs do not store prices; forms support up to five distinct sales/purchase lines; product quantity records do not snapshot units, so earlier unit changes cannot be reconstructed; invoices, payments, tax, currency, supplier returns, and refunds are absent; order values are not invoiced revenue |

An initial live operations report exists inside commerce; accounting-grade reporting, subscriptions, integrations, supplier returns, and operational/hosting modules are not yet present. Customer returns are implemented as a physical inspection/restock workflow. Sales and purchasing are at an early functional-slice stage, not production-ready.

## Data model

```mermaid
erDiagram
  ORGANIZATION ||--o{ MEMBERSHIP : has
  USER ||--o{ MEMBERSHIP : joins
  ORGANIZATION ||--o{ CATEGORY : defines
  ORGANIZATION ||--o{ PRODUCT : owns
  CATEGORY ||--o{ PRODUCT : groups
  PRODUCT ||--|{ PRODUCT_CODE : identified_by
  ORGANIZATION ||--o{ PRODUCT_CODE : scopes
  ORGANIZATION ||--o{ STOCK_LOCATION : operates
  PRODUCT ||--o{ STOCK_BALANCE : counted_at
  STOCK_LOCATION ||--o{ STOCK_BALANCE : holds
  SALES_ORDER ||--o{ STOCK_RESERVATION : reserves
  PRODUCT ||--o{ STOCK_RESERVATION : reserved
  STOCK_LOCATION ||--o{ STOCK_RESERVATION : reserved_at
  QUOTE ||--o| SALES_ORDER : converts_to
  PURCHASE_ORDER ||--o{ GOODS_RECEIPT : receives
  SALES_ORDER ||--o{ SALES_RETURN : returned_from
  SALES_RETURN ||--|{ SALES_RETURN_LINE : records
  SALES_ORDER_LINE ||--o{ SALES_RETURN_LINE : returned
  SALES_RETURN_LINE }o--o| STOCK_TRANSACTION : restocks_via
  ORGANIZATION ||--o{ STOCK_TRANSACTION : owns
  USER ||--o{ STOCK_TRANSACTION : records
  STOCK_TRANSACTION ||--|{ STOCK_MOVEMENT : contains
  PRODUCT ||--o{ STOCK_MOVEMENT : changes
  STOCK_LOCATION ||--o{ STOCK_MOVEMENT : changes_at
  STOCK_LOCATION ||--o{ STOCKTAKE : counted_at
  STOCKTAKE ||--|{ STOCKTAKE_LINE : includes
  PRODUCT ||--o{ STOCKTAKE_LINE : counted
  ORGANIZATION ||--o{ IMPORT_BATCH : stages
  IMPORT_BATCH ||--|{ IMPORT_ROW : previews
```

`ProductCode` is the single uniqueness domain for a tenant's generated primary identifiers and alternate references. A conditional uniqueness constraint allows at most one primary code per product. The service layer creates a product and its primary code atomically. The database does not enforce cross-table tenant foreign-key consistency for every relationship; write services validate tenant ownership and views derive tenant scope from an active membership. Admin mutation is disabled for catalog models to avoid bypassing these services.

Supplier-code writes use supplier-before-product lock order. When an import explicitly links supplier codes to an existing product, it applies that group's opening-stock movements first, then locks active supplier rows in stable primary-key order before inserting the reviewed mappings. A uniqueness race aborts the full import transaction.

`StockBalance` is a transactionally maintained projection. `StockMovement` stores signed quantity deltas and is treated as append-only by the app; admin cannot add, edit, or delete movements. A transfer creates equal opposite movements for source and destination in one atomic transaction. The database enforces nonnegative balances. Stock history remains when a product is archived.

## Current browser contracts

| Method and path | Capability | Tenant/role rule |
| --- | --- | --- |
| `POST /signup/` | Create a user, organization, and owner membership in one transaction | Development only (`DEBUG`); disabled by default and outside development until email verification and abuse controls exist |
| `POST /organizations/switch/` | Change active organization | Authenticated; target must be an active membership |
| `/account/password/change/` | Change the signed-in user's password using current-password and configured Django validators | Authenticated; Django rotates the session auth hash so the current session remains signed in; no email service required |
| `GET /dashboard/` | Show workspace summaries and the next setup step or routine stock actions | Active member; setup write actions are shown only to catalog managers and stock actions only to stock operators |
| `/organizations/members/` | Add an existing account by registered email; manage role/active status | Owner/admin only; owners may grant admin, administrators cannot promote users to admin; owner/self access changes are blocked |
| `GET /organizations/members/export.csv` | Export tenant membership and invitation status metadata | Owner/admin only; current organization is scoped; passwords and invitation tokens are never exported; response is formula-safe and private/no-store |
| `/organizations/members/` invite form and `/join/<token>/` | Create and accept one-time invitation link; pending links can be revoked | Owner/admin creates; token is hashed at rest, expires after seven days, accepts once; production acceptance requires sign-in to the matching existing account; development-only new-account acceptance pending verified email; responses use no-store/no-referrer; no outbound email is sent |
| `GET /catalog/products/` | Search by name or exact primary/alternate code; optionally view archived items; show aggregated on-hand/reserved/available totals at recorded locations on the current page | Any active member; organization derived from session membership; products without a balance row are labeled distinctly from a zero balance |
| `GET /catalog/search/` | Quickly find up to 20 active products by name or exact primary, alternate, or supplier code and view per-location on-hand/reserved/available stock | Any active member; current organization only; matching supplier names are shown for supplier-code results; same-code matches from different suppliers remain separate product results; no-store response; stock-entry action is hidden for read-only members |
| `GET /catalog/products/labels/` and `/catalog/products/labels/print/` | Select up to 50 active products and render printable name/code/QR labels | Any active member; selected products are reloaded by current organization and archived products are rejected; QR payload is the exact saved primary code; response is private/no-store and read-only |
| `POST /catalog/products/new/` | Create a product, generated/preserved primary code, alternate references, and optional preferred supplier | Owner/admin/manager; supplier choices are active suppliers in the current tenant |
| `POST /catalog/products/<id>/edit/` | Change product details/add aliases while retaining primary code and old aliases; set or clear preferred supplier | Owner/admin/manager; tenant-scoped product and supplier choices |
| `POST /catalog/products/bulk-edit/` | Apply a category and/or unit change to up to 50 selected active products | Owner/admin/manager; tenant-scoped product/category choices; product rows are locked and updated atomically; identifiers and balances are not changed |
| `GET /catalog/products/<id>/` | View product codes, details and per-recorded-location on-hand, reserved and available stock | Active organization member; product and stock balances are tenant-scoped; availability subtracts open customer reservations |
| `POST /catalog/products/<id>/supplier-codes/`, `/catalog/products/<id>/supplier-codes/<code>/delete/` | Add or remove an exact supplier-specific product reference | Owner/admin/manager; additions require an active tenant product and supplier; code is normalized, uniqueness is per tenant and supplier; deletion is tenant/product scoped |
| `POST /catalog/products/<id>/archive/`, `/restore/` | Preserve history while hiding/restoring product | Owner/admin/manager; tenant-scoped ID |
| `POST /catalog/locations/new/` | Add a stock location | Owner/admin/manager |
| `POST /inventory/new/` | Receive, issue, adjust, or transfer stock; select a product manually, by keyboard scanner, or with a supported browser camera; adjustment can enter a signed delta or an actual on-hand count | Owner/admin/manager/staff; receive/issue/transfer form quantities must be positive; actual counts lock and compare the previously observed balance before ledger adjustment; product/location IDs are tenant-scoped; camera detection runs locally with manual/keyboard fallback |
| `GET /inventory/export.csv` | Stream the signed stock movement ledger for local analysis or migration | Any active member; movement, transaction, product and location are constrained to the current organization; spreadsheet formulas are neutralized and response is private/no-store |
| `GET /inventory/availability/` | Read current on-hand, open reservation, and available quantities for a selected product/location or exact scanned code | Owner/admin/manager/staff; only active tenant products/locations and exact tenant codes resolve; private/no-store; display is advisory and transaction service rechecks writes |
| `/inventory/reorder/`, `/inventory/reorder/new/`, `/inventory/reorder/<id>/edit/` | View advisory replenishment suggestions and configure per-product/location reorder point and target | Any active member may view; owner/admin/manager may configure; read-only, tenant-scoped rules; no automatic stock or PO mutation |
| `/inventory/stocktakes/`, `/inventory/stocktakes/new/`, `/inventory/stocktakes/<id>/` | Start a location count, record product quantities, review variances, post or cancel | Active staff may start and record counts; owner/admin/manager may post or cancel; counts are tenant-scoped and posting is atomic, ledger-backed, reservation-protected, and rejected if any movement occurred since the snapshot |
| `GET /inventory/stocktakes/<id>/worksheet.csv`, `POST /inventory/stocktakes/<id>/` with `action=import_worksheet` | Download a count worksheet and import up to 500 completed physical counts | Tenant-scoped; worksheet includes its stocktake ID and locked expected quantities, accepts only matching active listed product codes, and rejects duplicates, malformed rows or stale snapshots before any counts are saved; posted stock still changes only through the normal stocktake ledger flow |
| `POST /imports/` | Stage CSV/XLSX rows for review | Owner/admin/manager; 5 MB, 500 rows |
| `POST /imports/<uuid>/commit/` | Commit an error-free import and opening balances atomically | Owner/admin/manager; batch scoped to active organization |
| `GET /imports/export.csv` | Export products, codes, locations, and balances | Any active member; formulas neutralized |
| `POST /imports/<batch>/revalidate/` | Recheck a staged product import after missing categories or locations are created | Owner/admin/manager; preview batch and rows are locked and tenant-scoped; full row validation runs again before commit |
| `/commerce/customers/` and `/commerce/customers/new/` | Browse/create/edit/archive/restore customers | Read for active members; writes owner/admin/manager |
| `/commerce/suppliers/` and `/commerce/suppliers/new/` | Browse/create/edit/archive/restore suppliers | Read for active members; writes owner/admin/manager |
| `/commerce/customers/export.csv`, `/commerce/suppliers/export.csv` | Export the tenant's customer or supplier directory, including archived records | Any active member; formula-neutralized UTF-8 CSV attachment with private no-store caching |
| `/commerce/quotes/export.csv`, `/commerce/orders/export.csv`, `/commerce/orders/deliveries/export.csv`, `/commerce/purchases/export.csv`, `/commerce/returns/export.csv` | Stream tenant commercial documents as one CSV row per line and one blank-line row for documents without lines; delivery exports retain each durable dispatch and its exact line quantities | Any active member; record, party, location and line-product relations are constrained to the active organization; chunked iteration keeps memory bounded, text fields are spreadsheet-formula neutralized, numeric saved quote/order prices are retained with an explicit no-currency/no-tax column name, and POs/returns/delivery notes export no invented unit price/refund |
| `/commerce/customers/import/`, `/commerce/suppliers/import/`, `/commerce/directory-imports/<id>/` | Upload a 5 MB/500-row CSV in the export schema, inspect validation, then commit all contacts atomically or discard the staged values | Owner/admin/manager; existing and in-file case-insensitive duplicates block commit; import does not create transaction history; preview pages are tenant-scoped and no-store |
| `/commerce/quotes/` | Browse, create, accept and convert quotes to orders | Read active members; changes owner/admin/manager; quotes never reserve stock until conversion |
| `GET /commerce/reports/` | Review current stock by location, recent movements, products with positive stock and no issue in the selected period, quote counts, sales order values by current status and approved inbound quantities | Any active member; organization-scoped; date windows limited to 7, 30 or 90 days; no accounting, tax, cost, or currency claims |
| `/commerce/returns/`, `/commerce/returns/new/`, `/commerce/returns/<id>/` | Record physical returns against dispatched order lines; manager inspects and selects the resellable quantity to put back into stock | Active stock operators may record; owner/admin/manager may approve or reject; tenant-scoped; pending goods never affect available stock; restock uses an idempotent ledger receive; refunds/credit notes are not implemented |
| `/commerce/orders/`, `/commerce/orders/new/?copy_from=<id>`, `/commerce/orders/<id>/confirmation/`, `/commerce/orders/<id>/picking-list/`, `/commerce/orders/<id>/deliveries/<dispatch>/` | Browse per-product ordered/dispatched progress; create or repeat an order from editable prior values; print a read-only operational order confirmation and live picking list; record partial dispatches and print durable delivery notes | Read active members; list progress is a tenant-scoped, read-only view of each line's ordered/fulfilled quantities and cancellation state; repeat-order GET only prefills up to five active lines and writes nothing; POST uses normal validation/reservation service; documents show saved descriptions/codes and current order fulfillment status and do not change stock; price/tax/currency/payment details are omitted until configured; each new dispatch and its note lines commit with the inventory ledger; notes snapshot customer/location/code/description/actual quantities; create/cancel owner/admin/manager; staff may dispatch |
| `/commerce/purchases/`, `/commerce/purchases/new/?copy_from=<id>` | Create or repeat an editable purchase-order draft, approve and receive lines | Read active members; repeat-order GET only prefills up to five active source lines and writes nothing; partially received approved orders use outstanding quantities, while mixed fully/partially received source lines are blocked; the ordinary POST service creates a fresh draft without copying approval, receipt or assisted-suggestion state; managers are warned to review existing inbound commitments; create/approve owner/admin/manager; staff may receive only approved PO lines; receipt scan checks that PO supplier's exact code first, then falls back to global codes; assisted suggestions use signed tenant-bound snapshots and revalidate under shared stock locks before approval |

Forms are the UI contract; no stable external API contract has been published.

## Replenishment rule semantics

- A manager configures a nonnegative reorder point and a strictly higher target for one active product at one active location; only one rule is allowed for that organization/product/location.
- The current suggestion is calculated on demand: **inventory position = on hand − open reservations + unreceived quantity on approved purchase orders**. Draft POs are excluded because they are not approved commitments. Missing balances count as zero.
- When inventory position is at or below the reorder point, suggested quantity is target minus inventory position. The page is a deterministic rule calculation, not a forecast, scheduled alert, purchase commitment, or automatic order.
- One or up to five same-location one-hour signed suggestions can prefill one draft PO; the list supports selecting multiple suggestions. A preferred supplier is preselected only when the selected products' configured active suppliers resolve to one supplier. The employee can choose another supplier and explicitly approves the draft. Each assisted product/quantity must match its signed snapshot at creation. Every PO approval locks product/location balances, and assisted lines are recalculated against current stock, reservations and approved inbound before approval. All approvals share those locks so simultaneous assisted POs cannot both commit one stale suggestion. Changed suggestions require a fresh draft; manual POs remain available. No supplier message is sent.
- Rule, product, location, balance, reservation and inbound lookups are scoped to the active organization; rule creation/edit is limited to owner/admin/manager.

## Transaction and idempotency rules

- Resolve organization and actor from authenticated request membership. Do not trust a posted tenant or actor ID.
- For product writes, validate category ownership, allocate generated codes under a locked per-prefix sequence, and rely on a database uniqueness constraint as the final collision guard.
- For inventory writes, validate active membership and product/location ownership, sort location IDs before locking balances, check nonnegative result and create balances/movements/transaction within one database transaction.
- Each stock request carries an organization-scoped UUID idempotency key plus a canonical payload fingerprint. A retry with the same key and payload returns the prior transaction; reuse for a different payload is rejected.
- Each non-empty sales dispatch creates one tenant-scoped dispatch header and its actual quantity lines alongside reservation consumption and stock ledger writes. A line stores the order description and primary code captured at dispatch and links the issued stock transaction; header and lines roll back if any dispatch write fails. Replaying the same dispatch UUID/payload does not duplicate lines.
- Each import commit runs as one database transaction. A failed row or concurrent identifier conflict rolls back the whole batch. The batch becomes completed only after all rows and opening stock movements persist.
- Import files are not retained. Parsed tenant-bound preview rows and validation errors are persisted until future retention controls are designed. Repeated primary codes group into one product only when product details and aliases match and each row targets a distinct location. Conflicting grouped rows require review; this lets multi-location exports round-trip without merging ambiguous products.

## Next architecture decisions

1. Add user invitations, membership/role administration, account recovery, and rate limiting before multi-user pilots.
2. Add supplier/customer records with explicit tenant constraints and immutable document snapshots before sales/purchasing work.
3. Extend commerce to durable immutable price/currency/tax snapshots; maintain the invariant available stock = on-hand less open reservations.
4. Expand dashboard/replenishment alert delivery beyond page-open reconciliation only after an affordable background-job approach is selected and operationally reviewed.
5. Add barcode scanning and bulk count entry to reduce stocktake administration after an approved workflow/UI design is available.
5. Revisit PostgreSQL row-level security only with a tested connection-pool and transaction-scoped tenant context; current application query scoping remains the primary control.
6. Specify retention, deletion, export, audit, backups, recovery, and deployment only after hosting and POPIA/legal review.
7. Keep public signup disabled outside local development until verified email ownership, delivery, and abuse controls are in place.
