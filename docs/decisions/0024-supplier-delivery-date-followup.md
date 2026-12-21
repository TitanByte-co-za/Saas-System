# Supplier delivery date and review reminder

## Decision

Allow a workspace manager to record, update, or clear an optional expected delivery date on an approved purchase order. When the date is before the workspace's current local date and any ordered quantity remains unreceived, surface a bounded dashboard task for a manager to review.

## Safety and scope

The date is entered from supplier information by a person. The task is tenant-scoped, capped at eight purchase orders, and read-only. It neither contacts the supplier nor changes order status or stock. Draft, received, cancelled, undated, and fully received purchase orders do not appear. A manager can clear an outdated date.

## Validation

Focused task and view tests cover tenant isolation, the overdue boundary, open/partial quantity behavior, completed/cancelled exclusion, bounds, manager-only POST changes, invalid-date rejection, and date clearing. The purchase-order list and manager dashboard integration are covered by `commerce.test_dashboard_tasks` and `accounts.tests.DashboardSetupTests`.

## Migration

Commercial purchase-order exports include the optional expected delivery date. The staged draft PO importer validates ISO format and consistency across lines, then preserves the value on the imported draft. This does not activate the order, affect stock, or contact a supplier.
