# Engineering progress

Last updated: 2026-12-19

## Current checkpoint

Repository started with a README only. Product docs were inspected and are preserved in `docs/product/`; no approved stack or SHA-LIA design files existed. Chosen provisional stack: Django 5.2 LTS with PostgreSQL hosted support and SQLite local setup. Current work covers organization/catalog/inventory/import, guarded stocktake reconciliation, threshold-based advisory replenishment, supplier/customer management, physical customer returns, an operational report, and an early tested sales/purchasing slice. Do not describe the product as complete or production-ready.

## Completed

- Read both supplied product documents and classified confirmed requirements, proposals, targets, and unresolved commercial decisions.
- Inspected repository; no existing application code or project instruction files.
- Verified GitHub read access to the selected origin during environment onboarding.
- Recorded initial stack/architecture decision, requirements traceability, and threat model.
- Subagents independently reviewed requirements, stack, and security checklist; findings were integrated into the docs and implementation plan.
- Implemented account signup, organization membership context, basic roles, product categories/catalogue, generated and preserved codes, aliases, product edit/archive/restore, stock locations, and receive/issue/adjust/transfer ledger workflows.
- Implemented staged CSV/XLSX product/opening-stock preview and all-or-nothing commit, plus tenant-scoped CSV export with spreadsheet formula neutralization.
- Corrected multi-location export/import round-trip by grouping repeated primary codes only when product details and aliases match and rows target distinct locations.
- Disabled public signup outside development pending verified email and abuse controls; oversized emails are rejected before reaching Django's shorter username field.
- Added database migrations and local developer setup instructions.
- Added commercial models and usable provisional pages for customer records, quotes, quote acceptance/conversion, quotes, purchase orders and sales orders (up to five distinct product lines each), reservations, partial dispatch and cancellation, plus purchase order draft, approval and partial goods receipts. Quote creation/acceptance does not alter stock; conversion reserves it. Receipts and dispatches use tenant-scoped idempotency and write to the inventory ledger.
- Extended quote and purchase order creation forms to accept up to five distinct product lines, with tenant-scoped product choices, required/valid quantity and price checks, duplicate-line rejection, and end-to-end coverage.
- Added tenant-scoped supplier and customer list/create/edit/archive/restore screens. Purchase order setup now works in a fresh workspace; archived records remain available for historical documents. Party names are case-insensitively unique in the database, and the migration stops with a clear error if legacy case variants must be resolved before applying it.
- Added configurable per-product/per-location reorder rules with reorder point and target levels. A live replenishment view and dashboard count calculate inventory position as on-hand minus open reservations plus unreceived quantities on approved purchase orders. Suggestions can prefill a draft PO for review; drafts and recommendations never change stock, approve POs or contact suppliers.
- Added a guided single-location stocktake workflow with one-page bulk count entry and partial saves. Starting a count snapshots expected quantities for active products; staff record physical counts; managers can post or cancel. Posting locks affected balances, rejects any stock movement since the snapshot, verifies quantities again, protects open reservations, and atomically records non-zero differences through the existing idempotent stock ledger. Camera/barcode scanning and offline capture remain absent.
- Added a guided stale-stocktake restart. The detail page identifies changed balances/ledger activity for staff and managers, explains why posting is blocked, and lets stock operators cancel the stale attempt while atomically opening a fresh count at the same location. The old attempt remains in history. Per-product movement watermarks and locked balance snapshots avoid relying on timestamp precision and keep each new count boundary consistent with in-flight stock writes; the migration backfills watermarks for prior stocktakes.
- Added exact primary/alternate stock code scanning to stock transactions. A keyboard-wedge barcode scanner can focus the auto-focused code field; the tenant-scoped code lookup resolves to an active product before the normal stock ledger service is called. Camera scanning, QR generation and label printing remain absent.
- Added keyboard-wedge scanner lookup to stocktakes. Scanning a primary or alternate code jumps to that tenant-scoped product's physical count field; the staff member enters and saves the quantity through the existing partial bulk-count workflow. Camera scanning and offline capture remain absent.
- Added a tenant-scoped operations report with 7/30/90-day windows: current on-hand/available stock by location, movement totals, quote counts, current sales order values/status, approved inbound quantities and replenishment flags. Order amounts are not accounting revenue; the system still has no currency, tax, cost, invoicing or payments model.
- Added a physical customer-return workflow. Stock operators record received quantities only for actually dispatched order lines; pending/rejected items do not affect sellable stock; managers review the return and may restock only inspected resale quantity via an idempotent ledger receive. Per-order locks and persisted pending/accepted/rejected quantities prevent over-return. Refunds and credits are outside the current accounting scope.
- Bound replenishment-assisted draft POs to a one-hour signed, tenant-specific suggestion snapshot. Creation verifies the snapshot and exact suggested line; approval rechecks position and quantity under sorted rule and shared stock-balance locks. Manual POs also lock all affected balances, so concurrent approvals cannot both rely on one unapproved inbound snapshot. Stale drafts stay unapproved and need a fresh suggestion.
- Added product-description snapshots to sales and purchase lines. Quote descriptions are copied into converted orders, and order/PO screens show saved descriptions after product renames. A repeat-safe chunked migration backfills existing lines from the product name available at migration time; earlier overwritten names cannot be reconstructed. Price, cost, tax and currency snapshots remain open work.
- Added PostgreSQL and SQLite tests for reorder thresholds, no-balance handling, reservation/inbound arithmetic, draft-vs-approved PO handling, partial receipts, tenant/role filtering, supplier-to-receipt workflow, case-insensitive party uniqueness, and recommendation-to-draft prefill.
- Added owner/admin membership management for existing accounts, with role boundaries, deactivation/reactivation, tenant scoping, and guardrails that protect owner and self access. Added one-time, seven-day invitation links with role checks, email matching for existing accounts, revocation/acceptance row locks, token hashing, and no-store/no-referrer response headers. Link sharing is manual; the app does not send email. New account creation from an invite is development-only until verified email is available; production invitees must use an existing account.
- Added database-backed login failure throttling: 15 failed attempts per identifier or 100 per client address over 15 minutes return HTTP 429; stored identifiers are keyed hashes and old records are pruned on later login POSTs. This is best-effort under concurrent requests and needs deployment proxy review.
- Allowed staff to perform warehouse dispatch and approved purchase receipts while keeping order creation/cancellation, quote conversion, and PO approval in manager roles.
- Updated stock views and the dashboard to show/measure availability as on-hand less open reservations; added an index for reservation lookup by tenant/product/location.
- Fixed discovered commerce/inventory defects: fulfilled reservations are released before issue checks, final dispatch retries are accepted, duplicate order products return validation errors, negative stock reductions protect reservations, and PO approval locks the state transition.
- Bounded stock, order, quote, receipt, and price amounts to the corresponding database decimal field capacity; PostgreSQL persistence tests cover both normal operations and overflow rejection.
- Made debug mode default off; developers must explicitly set `DJANGO_DEBUG=1`, reducing the chance of an unset deployment variable enabling local-only behavior.
- Used four agents for independent requirements, architecture, code, and security reviews; fixed findings and re-reviewed the current commerce implementation.
- Visually checked the local dashboard, quote list and quote form. The review found a crowded header after adding commercial navigation; CSS now uses a separate horizontally scrollable nav row at intermediate desktop widths. Local test account and organization were removed after visual checks.

## In progress

- Continue product development from the documented outstanding requirement list.
- Account recovery, verified email, and automated invitation delivery remain unimplemented; existing-account invitation acceptance is available in production, while creating an invited account is development-only.
- Continue expanding functional slices while preserving an integration path for SHA-LIA design handoff.

## Not implemented / known blockers

- Invoices, payments, tax/currency configuration, full commercial document snapshots/numbering, accounting reports, forecast/alert automation, subscriptions, integrations, supplier returns, camera QR workflows, and advanced modules. Stocktaking is currently single-location and has no scan capture or offline workflow. Customer returns cover physical goods and inspected restock only; they do not issue refunds, credits, or replacement sales.
- Quote, purchase and sales entry support up to five distinct product lines. Reorder suggestions are rule-based snapshots, not forecasts or scheduled alerts. No quote/PO PDF or customer communication is implemented.
- Import currently assumes fixed/common column headers, requires categories and locations to exist, and supports at most 500 rows/5 MB. It is not a general-purpose migration or field-mapping engine.
- SHA-LIA visual assets are not present; current styling is provisional.
- Final stack, hosting, billing provider, prices, trial, tax rules, retention policy, and launch timing need owner/professional decisions.
- PostgreSQL concurrency for stock issue and order reservation is tested, but production deployment, backup/restore, monitoring, accessibility audit, load test, and penetration review are not yet evidenced.
- Verified email and public registration, automated invitation delivery, password recovery, audit retention, proxy-aware rate-limit identity, and professional POPIA/tax review remain production/pilot blockers. Reorder suggestions currently appear on dashboard/page requests; no periodic notification worker exists.
- The invitation URL is a bearer credential and can appear in browser history and server access logs; pages now set no-store/no-referrer headers, and links must be shared privately. The cloud environment onboarding draft now contains reproducible Django install/check and local start instructions. The draft save is confirmed, but the user must review and publish it in environment settings to apply it for new instances.

## Exact next actions

1. Add camera/QR capture for stock transactions and stocktakes; scan-assisted count entry and offline capture remain absent.
2. Add verified email, account recovery, and safe supplier/customer communication only after provider configuration and privacy review.
3. Add complete price/cost snapshots and commercial document numbering when currency and tax policies are decided; deepen reports to distinguish fulfilled sales demand from other stock issues.
4. Expand database-enforced tenant consistency where supported, and race assisted approval against stock receipts/reservations under PostgreSQL.
5. Complete accessibility/usability, backup/restore, monitoring, load and deployment readiness work after hosting is selected; keep production and live billing disabled until explicitly authorized.

## Validation log

- `python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt` — passed at initial setup.
- `DJANGO_DEBUG=1 .venv/bin/python manage.py test --verbosity 1` using SQLite — passed 96 tests; seven PostgreSQL-specific locking/concurrency tests were skipped as intended.
- `DJANGO_DEBUG=1 DATABASE_URL=postgresql://…@127.0.0.1:55433/stocksystem DATABASE_SSLMODE=disable .venv/bin/python manage.py migrate --noinput` against a fresh PostgreSQL 17 container — all migrations, including the stocktake movement-watermark backfill, applied successfully.
- The same fresh PostgreSQL 17 configuration with `manage.py test --verbosity 1` — passed all 96 tests, including seven PostgreSQL locking/concurrency tests, stale-stocktake restart, and stocktake scanner lookup; the temporary container was stopped and removed.
- `DJANGO_DEBUG=1 DATABASE_URL=postgresql://…@127.0.0.1:55432/stocksystem DATABASE_SSLMODE=disable .venv/bin/python manage.py migrate --noinput` using an ephemeral PostgreSQL 17 container — all migrations applied.
- Same ephemeral PostgreSQL 17 configuration with `manage.py test --verbosity 1` — passed all 91 tests, including concurrent stock issue, concurrent idempotent stock replay, concurrent order reservations, concurrent single-post stocktake, concurrent return cap and inspection approval, concurrent assisted PO approvals, stale signed-suggestion creation/approval checks, draft quantity tampering rejection, tenant-scoped operations report, quote/order/dispatch UI journey, fresh-tenant supplier-to-receipt flow, multi-line quote/PO creation, reorder availability/reservation/approved-inbound calculations, case-insensitive party uniqueness, recommendation-to-draft prefill, return inspection and actual-dispatch caps, product rename snapshots across quotes/orders/POs, primary/alternate barcode scan flows, malformed stocktake input, bulk count saves, and atomic/stale-count/UI workflows. Container stopped and removed after validation.
- `DJANGO_DEBUG=1 .venv/bin/python manage.py check`, `makemigrations --check --dry-run`, and `git diff --check` — passed.
- `.audit-venv/bin/pip-audit --cache-dir .cache/pip-audit -r requirements.txt` — passed: no known vulnerabilities in declared dependencies at scan time.
- `DJANGO_DEBUG=0 ... manage.py check --deploy` with a non-production placeholder secret and PostgreSQL-shaped config — only expected HSTS warning because no approved HTTPS domain/host policy exists.
- `env -u DJANGO_DEBUG .venv/bin/python manage.py check` — fails closed on the missing production secret, as intended; local commands must explicitly set `DJANGO_DEBUG=1`.
- Manual source review by code/security agents — fixed production-unsafe debug default, dispatch/reservation defects, adjustment under-reservation, approval locking, and decimal field overflow. No native source scanner was available in this environment.
- Security, architecture, and code-review agents reviewed supplier CRUD and the new reorder paths; their tenant and role checks passed review, and the case-insensitive uniqueness mismatch they identified was resolved at the database level. Security and test-gap agents re-reviewed invitations, membership, and tenant/concurrency coverage. Invitation pages now prevent caching and referrer propagation; remaining URL-log exposure and best-effort concurrent throttle behavior are documented.
- Stocktake design and test-gap agents reviewed concurrency, tenant boundaries, reservation handling, atomic rollback and key test cases. Security review found and led to a fix for malformed line IDs causing a server error; tenant/role/staleness/atomicity/double-post controls passed review. Archiving a product mid-count can block posting until it is restored or the count is cancelled.
- Security review of returns confirmed tenant/role enforcement, physical dispatch caps, retry and atomic-restock handling. It found an undispatched line in the selection form for partially dispatched orders; the queryset now matches each line to its fulfilled reservation and has regression coverage.
- Architecture, security, and code-review agents reviewed the stale-suggestion snapshot and approval lock plan. Security found no tenant or signing bypass; code review caught and led to a fix for draft quantity changes after creation. Concurrent approval tests pass on PostgreSQL.
- Requirements and code-review agents reviewed commercial description snapshots and migration coverage. Lines preserve names from creation/conversion; the historical backfill cannot reconstruct names changed before migration.
- `git diff --check` — passed.
- `manage.py check --deploy` in local debug mode emits expected deployment warnings; no deployed hosting configuration or HSTS policy is configured. Production settings require a strong secret, PostgreSQL, secure cookies, and TLS redirect. HSTS remains unset until hosting/domain is approved.
