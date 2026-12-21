# Decision 0004: Persist deterministic reorder alert episodes

## Status

Accepted for the provisional product.

## Context

Reorder rules already compute projected inventory as on-hand less open reservations plus remaining quantity on approved purchase orders. Suggestions are deterministic, advisory, and require a person to prepare and approve a purchase order. Before this decision, the dashboard and replenishment page showed only a live count; there was no persisted notice state to acknowledge or track recovery.

## Decision

- Persist an alert episode per reorder rule with active, acknowledged, and resolved states.
- Enforce at most one active or acknowledged episode per rule in the database. Keep resolved episodes as history; a later shortage creates a new episode.
- Reconcile alerts from the existing recommendation calculation when an authorized member opens the dashboard or replenishment page.
- Let active stock operators acknowledge a notice. Acknowledged notices remain acknowledged while stock stays below the rule, resolve after recovery, and reopen as a new active episode if the shortage returns.
- Scope alert records through their tenant-owned reorder rule, so an alert cannot carry a second, mismatched organization ID.
- Do not add a scheduler, email/push provider, automatic PO creation, or approval.

## Consequences

Customers see current low-stock notices when they open Replenishment, and acknowledgement/recovery state persists across sessions. The dashboard shows existing episodes and live recommendations read-only. Notice detection is not scheduled and does not run while nobody opens Replenishment or an operator does not run the `reconcile_reorder_alerts` command. Stock may change immediately after reconciliation; the next run refreshes the notice state. Future recurring operation needs an affordable host scheduler; outbound notification delivery needs a separate provider and privacy decision.

## Validation

Tests cover repeated reconciliation, acknowledgement permissions, recovery and recurrence, no automatic purchasing, and concurrent PostgreSQL reconciliation. The database partial unique constraint protects against duplicate open episodes.
