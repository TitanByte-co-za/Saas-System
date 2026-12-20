# Product requirements and traceability

Source material: `TitanByte_StockSystem_Autonomous_Master_Prompt` and `TitanByte_StockSystem_Master_Project`. These files were supplied in the task attachments; the master prompt is an engineering mandate and the DOCX is an internal product specification. Neither is an authorization to deploy, incur charges, use customer data, or make commercial commitments.

## Confirmed outcomes

| ID | Requirement | State |
| --- | --- | --- |
| P-01 | Industry-independent, modular inventory and business operations SaaS | Product direction; modular foundation started |
| P-02 | Organizations, users, roles, server-side tenant authorization | Partial: local-only signup, org membership/context, role management, one-time expiring invitations and signed-in password changes; production public signup is disabled; automated email delivery and account recovery are missing; login failures are throttled |
| P-03 | Stable product identity, preserved primary codes, searchable aliases, tenant-scoped uniqueness | Partial: product/category/location CRUD, code generation, alias search, optional preferred supplier, tenant-safe bulk category/unit edits, active-product QR label printing that encodes the exact primary code, and keyboard/camera scanner lookup where supported; product details show per-location on-hand, reserved and available stock; variants remain |
| P-04 | Stock by actual location, audited movements, reservations, transfers, reconciliation | Partial: receipt/issue/adjust/transfer ledger, reservation guard, single/bulk dispatch and receipt movements, per-location reorder suggestions, selected multi-product assisted PO drafts and persistent acknowledged/resolved in-app alert episodes; transaction entry shows tenant-scoped live on-hand/reserved/available estimates for selected or scanned products, offers a stale-balance-checked “set actual on hand” adjustment, and still rechecks all writes server-side; guided bulk count entry and offline-friendly CSV worksheets save counts while variances still post through the ledger, stale counts offer a fresh locked snapshot while preserving the old attempt, and product labels can be printed for scanning during transaction or count work; scheduled/background delivery remains |
| P-05 | Import, migration, reconciliation, usable export, non-hostage retention | Partial: staged CSV/XLSX product import/export, exact source-column mapping, safe all-or-nothing commits, in-preview product-row correction with full-batch revalidation, exact existing-code review with explicit opening-stock reuse that leaves product details/codes unchanged, setup links that prefill missing category/location details and recheck all rows after setup, staged customer/supplier directory import, and formula-safe product, directory, report, full signed movement-ledger and streamed quote/sales-order/purchase-order/return line exports including archived products/parties; a portability page links available downloads and states gaps. Account credentials are never exported; broader duplicate reconciliation, full stock reconciliation, account-level data, and an importable commercial round-trip remain |
| P-06 | Sales, purchasing, fulfillment, returns and correct inventory effects | Partial: tenant-scoped customer/supplier CRUD, preferred suppliers for products, assisted replenishment drafts prefilled with the preferred supplier, printable/shareable purchase order and quote documents, internal quote acceptance/conversion, sales orders, reservations, single/bulk partial dispatch, single/bulk idempotent purchasing receipts, barcode-assisted lookup to open PO receipt and sales dispatch lines, inspected physical returns capped by dispatched quantity, and line-description snapshots; refunds, invoices, payments, tax, currency, document numbering and full commercial snapshots remain |
| P-07 | Accessible, responsive workflows; SHA-LIA owns visual design | Provisional responsive UI with contextual setup steps, role-appropriate dashboard actions, per-location stock visibility and product-prefilled transaction entry; formal accessibility/usability audit and design handoff pending |
| P-08 | Monthly subscriptions and configurable entitlements | Later; no prices/provider/live charges approved |
| P-09 | Privacy, auditability, backup/recovery, observability, maintainability | Partial: initial audit ledger, tenant-scoped operational reports, and Django security defaults; accounting reports, backup/recovery, observability, retention, privacy and production hardening remain |
| P-10 | Consider POPIA and applicable tax/invoicing requirements | Open professional review; no legal/accounting claims made |

## Confirmed stock code behavior

New default codes use the conceptual form `CATEGORY(3) + compressed product name + numeric identifier`, uppercase alphanumeric without separators. The supplied example is Filters / Oil Filter → `FILOF01`. Existing codes remain stable; renaming a product does not change them. Codes are references to one stable product identity, not separate stock balances. Ambiguous references must require review rather than silently merging.

The exact abbreviation and collision policy is an engineering decision and must be validated against cross-industry examples before it is considered final. The initial implementation uses word initials (preserving model/measurement tokens containing digits) and allocates a numeric suffix. Generated codes contain only uppercase letters and numbers. User-supplied primary codes and aliases are normalized to uppercase and may retain common separators so references such as `FIL-8921` remain searchable. It will not attempt fuzzy entity merging.

## Proposed, not guaranteed

The DOCX labels tenant accounts, roles, product/catalogue, locations, stock movement, import/export, commercial records, reporting, and audit as a proposed MVP. Its search-under-one-second, common tasks within three clicks, and 99.9% availability are future targets to measure, not guarantees. Forecasting, RFID, IoT, hardware, and offline support need pilot evidence.

## Open decisions

Final technology stack, hosting, pricing, payment provider, trial policy, launch date, tax/document settings, and approved UI designs are undecided. Engineering choices are provisional and reversible. Billing uses no live provider. No production deployment is authorized.
