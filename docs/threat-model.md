# Initial threat model

## Scope and trust boundaries

Current application scope: authenticated browser requests, Django views and service code, relational database, tenant-owned catalog/inventory/commercial records, file import/export, local static assets, and dependency-free management commands. The user browser and uploaded files are untrusted. The application and database are trusted computing components. External billing, email delivery, public API, production deployment, and a configured job scheduler are not implemented yet and require their own boundary review before introduction.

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
| Stale or inflated reorder suggestion or duplicate auto-prepared drafts | Use signed tenant-bound expiring snapshots; recompute suggestions after locking rules in stable order; skip rules already linked to a draft for the batch-preparation path; before any PO approval, lock rules and shared product/location balances, recompute position/quantity and reject stale or changed assisted lines; every approval path shares the balance locks. Draft generation is manager-triggered; no automatic approval, stock posting, or supplier transmission occurs. PostgreSQL draft-generation race coverage is implemented but must be rerun on PostgreSQL before relying on its concurrency guarantee in production. |
| Stale physical count overwrites valid stock activity | Snapshot expected balances, lock balances in stable product order at posting, reject any later movement or quantity mismatch, and post every variance in one transaction through the audited reservation-aware ledger; PostgreSQL race tests remain required |
| Automated signup or email-address squatting | Public signup is disabled by default. When an operator explicitly enables verified signup and delivery, the app stores only a password hash and HMAC token hash in an expiring pending record, creates account/workspace only after a one-time link is deliberately POST-confirmed, throttles by email/IP and rejects duplicate addresses generically. Passwords are length-bounded before validator work. Production invitation acceptance requires the existing matching account; invitees can first use verified signup when enabled. Signup email delivery, proxy identity, sender abuse monitoring, pending-record cleanup, and access-log token redaction require launch validation. Synchronous mail can still reveal known-address requests through response-time differences; reliable mitigation requires a separately operated outbox/worker, so the feature remains default-off pending deployment review. |
| Password guessing | Database-backed 15-minute failure window throttles repeated account/IP failures; stores keyed hashes rather than raw identifiers. The count-then-insert throttle is best-effort under concurrent requests; trusted proxy identity and rate-limit behavior need deployment review. |
| Password-reset abuse or account enumeration | Recovery is default-off; standard Django expiring single-use tokens, generic completion responses for known/unknown addresses, transactional HMAC-keyed per-email/IP throttle buckets, no-store and no-referrer pages, and generic failure logging including backends that report zero delivered messages; production configuration requires a delivery-capable backend and secure SMTP transport. Synchronous mail can still reveal known-address requests through response-time differences; an outbox/worker and schedule require a separately reviewed operations design. Proxy identity, reset-token access-log redaction, and actual delivery need launch validation. |
| Enquiry contact data in navigation logs/history | Enquiry search is submitted by POST; old GET search requests are redirected without reflecting the query; list/detail responses are no-store. Enquiry access remains tenant-scoped but read-only members can view the stored contact data; retention/deletion policy and employee data-access review remain open. |
| Local misconfiguration shipped to production | Production checks reject development secret/debug/SQLite; deployment checklist remains open |
| Hostile import files or spreadsheet formula injection | Stage and validate CSV/XLSX within size/row/column limits; reject malformed headings and cell overflow; parse XLSX with bounded archive expansion; neutralize spreadsheet formulas in catalog, operations, and directory exports. Customer/supplier imports stage at most 500 validated directory rows, block tenant and in-file duplicates, commit atomically, and clear staged personal values after commit, explicit discard, or 30-day expiry. `purge_expired_party_imports` clears inactive expired data; production scheduling is not configured. Complex product duplicate resolution and broader exports remain incomplete. |
| Invitation URL leakage | High-entropy one-time token is hashed at rest; invite page responses use no-store and no-referrer. The token remains visible in the URL and may be retained in browser history or server access logs; share links only through a trusted private channel and configure access-log redaction. |
| POPIA/privacy or retention gaps | Not yet assessed legally; add data inventory, export/deletion/retention controls and professional review |

## Residual scope

Reorder suggestions are signed snapshots and are revalidated under shared product/location locks at PO approval; changed recommendations must be regenerated. Preferred suppliers only prefill a draft, and no supplier is contacted automatically. Password recovery, verified public signup, and verified account-email changes are implemented behind separate default-off production switches and require an approved, configured delivery backend. Email-change requests require current-password confirmation, the token is stored as an HMAC hash, and the address changes only on a deliberate POST after a GET-safe one-use link. Email delivery remains synchronous, not a durable outbox. This document is a design model for current slices, not a penetration test or production security certification. Production deployment, outbound invitation email, API tokens, backups/restoration, audit retention, proxy-aware login-abuse controls, delivery monitoring, and legal review remain incomplete until implemented and evidenced. PostgreSQL concurrency has been tested but is not a substitute for a production review.
