# ADR 0002: Initial commerce and reservation behavior

- **Status:** Accepted provisionally
- **Date:** 2026-12-18

## Context

The product brief proposes sales and purchasing in the MVP, but leaves currency, taxes, document numbering, invoice/payment policy, and email delivery undecided. Commerce must affect stock correctly without forcing those decisions.

## Decision

- A quote stores tenant, customer, product, description snapshot, quantity, and unit price. Creating or accepting a quote has no inventory effect.
- Converting an accepted quote requires a location and creates one sales order; the unique source-quote relation prevents a second conversion.
- An order reserves per-product/location quantity in `StockReservation`. Available stock is computed as on-hand less the sum of unfulfilled and unreleased reservations.
- Dispatch reduces the stock ledger and consumes the corresponding reservation atomically. Cancellation releases only the remaining reservation. Direct issue, negative adjustment, and transfer cannot consume quantities held by other open orders.
- Purchase orders are draft until an owner/admin/manager approves them. Goods receipts are accepted only for approved orders, update on-hand through the stock ledger, and are idempotent.
- Prices are stored as entered with two decimal places. No tax, invoice, payment, currency conversion, PDF, or outbound customer email is implied.
- IDs and request keys are tenant-scoped in browser routes and service logic. PostgreSQL row locks serialize balance checks, order reservation, dispatch, and receipt.

## Consequences

The app can exercise a useful stock lifecycle without binding the business to a tax or payment scheme. Service and browser tests cover quote-to-order, dispatch, cancellation, purchase approval and receipt on SQLite and PostgreSQL. Commercial UI currently allows one line per quote/PO and up to five distinct product lines per order. Tax/currency snapshots, returns, invoice/payment policies, document numbering and multi-line quote/PO forms are follow-up work.
