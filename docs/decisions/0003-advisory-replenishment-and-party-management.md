# ADR 0003: Advisory replenishment and supplier/customer records

- **Status:** Accepted for the current functional slice
- **Date:** 2026-12-19

## Context

Purchase orders depended on supplier records, but there was no supplier screen for creating them in a new workspace. The dashboard only counted zero-available balances and did not support business-configured reorder levels. The product vision prioritizes reducing stock administration while retaining accuracy and approval.

## Decision

- Add tenant-scoped supplier/customer CRUD using soft archive so existing quotes, orders, purchase orders and receipt history retain their references.
- Enforce case-insensitive unique party names per organization and party kind at both form and database level. The migration fails clearly if case variants already exist rather than silently changing data.
- Add one `ReorderRule` per organization/product/location, with a nonnegative reorder point and a strictly higher target. Only active tenant-owned products and locations can be assigned through the UI.
- Calculate live inventory position as `on_hand - open reservations + unreceived quantity on approved purchase orders`. Draft orders are excluded. If position is at or below the threshold, show `target - position` as a proposed order quantity.
- Suggestions are read-only and may prefill a draft purchase order. A manager can choose a supplier manually or set an active preferred supplier and ask TitanByte to group eligible due suggestions into draft POs. A manager must review and explicitly approve every draft. The application does not send supplier messages or post stock from a suggestion.
- Run calculations with SQL subqueries and the existing database. Keep provider-independent alert and preparation operations as commands/requests; do not add a paid dependency or AI model for this slice.

## Consequences and limits

This improves stock awareness and makes the purchase-order journey usable from a fresh workspace without claiming forecasting or autonomous procurement. Recommendations are snapshots and can become stale between display, draft creation and approval; the operator must review them. There is no demand history/seasonality model, scheduled notification, pack-size rule, supplier integration, or purchase price. PostgreSQL/SQLite tests cover core arithmetic and UI handoff, but high-volume load behavior is not measured.

## 2026-12-21 implementation update

The later implementation added validated preferred suppliers, a workspace task center, and the dependency-free `reconcile_reorder_alerts` management command. The command makes the existing episode lifecycle callable by a future host scheduler, but no scheduler or outbound delivery is configured. Replenishment suggestions remain advisory: managers still prepare and approve purchase orders, and no supplier communication is sent. The command does not change the original rule calculation or approval boundary.

The replenishment page now also offers a manager-initiated action that groups due products with valid preferred suppliers into review-only draft POs by supplier and location (up to five lines each). The transactional service locks candidate rules, recalculates live suggestions, skips rules already attached to a draft, and reuses the signed-suggestion validation. It does not approve orders, move stock, or contact suppliers. A PostgreSQL concurrent-generation test is present; it must run on PostgreSQL before this concurrency property is treated as verified for production.
