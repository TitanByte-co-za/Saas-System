# Initial threat model

## Scope and trust boundaries

Current application scope: authenticated browser requests, Django views and service code, relational database, tenant-owned catalog/inventory/commercial records, file import/export, and local static assets. The user browser and uploaded files are untrusted. The application and database are trusted computing components. External billing, email delivery, public API, deployment, and background jobs are not implemented yet and require their own boundary review before introduction.

## Threat actors and assumptions

- A legitimate user may alter URL/object identifiers, replay requests, or submit forged forms.
- A user of one organization may intentionally seek another organization's data.
- Concurrent requests may try to consume the same stock.
- Future imported files may be malformed or contain spreadsheet formulas.
- Database administrators and host operators are privileged; their access and backups are operational controls, not enforced by this application.

## Assets

Organization membership and credentials; catalog and alternate identifiers; stock quantities and movement history; future customer/supplier and financial records; audit and export data; signing secrets and database credentials.

## Initial security invariants

1. Tenant scope comes from an authenticated active membership, never a posted organization identifier.
2. Every read or write is restricted to that organization; guessing another tenant's object ID yields no data and no mutation.
3. A product has a stable identity; primary code and alternate references are unique within a tenant and cannot silently merge products.
4. Inventory changes and ledger entries are committed atomically. Stock cannot become negative through concurrent or retried requests.
5. Open reservations cannot be consumed by manual issue, adjustment, or transfer. Dispatch releases its own reservation and reduces on-hand in one transaction. Receipt is permitted only against an approved purchase order and is idempotent.
6. Corrections are compensating movements; historical records are not silently rewritten.
7. Mutations require authenticated server-side authorization and CSRF protection in browser forms.
8. Secrets and personal data do not enter source control, logs, or setup instructions.

## Risks and planned controls

| Risk | Control / validation |
| --- | --- |
| Cross-tenant object access | Resolve organization from membership; use organization-scoped querysets; negative authorization tests |
| CSRF or unauthenticated mutation | Django auth + CSRF middleware; login-required mutations; client tests |
| Duplicate/replayed stock mutation | Idempotency key unique per tenant; transactional mutation and balance constraints; retry tests |
| Concurrent issue oversells stock | Lock balance row and check/modify inside one transaction; PostgreSQL race test required |
| Concurrent order reservations oversell stock | Lock organization/product/location balance row before checking reservations; PostgreSQL race test required |
| Forged quote, order, dispatch or receipt IDs | Scope every view/service lookup by active organization; current commerce browser paths receive service-level tenant tests |
| Duplicate quote conversion, dispatch or PO receipt | Unique per-tenant source quote/request key plus transaction fingerprint; replay tests |
| Over-return or returned goods silently inflate sellable stock | Cap physical returns against actually fulfilled reservation quantity, reserve pending/already reviewed quantities, serialize return requests, keep pending/rejected goods out of balances, and manager-restock only inspected resale quantity through the idempotent ledger |
| Duplicate/ambiguous codes | Tenant-scoped constraints, primary and alias conflict checks; explicit review for ambiguity |
| Forged tenant/actor fields | Ignore client-supplied tenant/actor; derive from request membership and user |
| Cross-tenant supplier, product, location or reorder rule | Scope forms and records to active organization; validate in commerce services; enforce unique tenant/product/location reorder rule; never trust IDs in GET prefill |
| Stale or inflated reorder suggestion | Use a signed tenant-bound expiring snapshot; validate it at draft creation; before any PO approval, lock rules and shared product/location balances, recompute position/quantity and reject stale or changed assisted lines; every approval path shares the balance locks; no automatic supplier transmission |
| Stale physical count overwrites valid stock activity | Snapshot expected balances, lock balances in stable product order at posting, reject any later movement or quantity mismatch, and post every variance in one transaction through the audited reservation-aware ledger; PostgreSQL race tests remain required |
| Automated signup or email-address squatting | Public signup is disabled outside local development; production invitation acceptance requires the existing matching account. New-account invite acceptance is development-only pending verified email. |
| Password guessing | Database-backed 15-minute failure window throttles repeated account/IP failures; stores keyed hashes rather than raw identifiers. The count-then-insert throttle is best-effort under concurrent requests; trusted proxy identity and rate-limit behavior need deployment review. |
| Local misconfiguration shipped to production | Production checks reject development secret/debug/SQLite; deployment checklist remains open |
| Hostile import files or spreadsheet formula injection | Stage and validate CSV/XLSX within size/row/column limits; reject malformed headings and cell overflow; parse XLSX with bounded archive expansion; neutralize spreadsheet formulas in catalog, operations, and directory exports. Customer/supplier imports stage at most 500 validated directory rows, block tenant and in-file duplicates, commit atomically, and clear staged personal values after commit, explicit discard, or 30-day expiry. `purge_expired_party_imports` clears inactive expired data; production scheduling is not configured. Complex product duplicate resolution and broader exports remain incomplete. |
| Invitation URL leakage | High-entropy one-time token is hashed at rest; invite page responses use no-store and no-referrer. The token remains visible in the URL and may be retained in browser history or server access logs; share links only through a trusted private channel and configure access-log redaction. |
| POPIA/privacy or retention gaps | Not yet assessed legally; add data inventory, export/deletion/retention controls and professional review |

## Residual scope

Reorder suggestions are signed snapshots and are revalidated under shared product/location locks at PO approval; changed recommendations must be regenerated. Preferred suppliers only prefill a draft, and no supplier is contacted automatically. This document is a design model for current slices, not a penetration test or production security certification. Production deployment, outbound invitation email, password recovery, public signup verification, API tokens, backups/restoration, audit retention, proxy-aware abuse controls, and legal review remain incomplete until implemented and evidenced. PostgreSQL commerce concurrency has been tested but is not a substitute for a production review.
