# TitanByte StockSystem user guide

This guide describes the current working application. Screens and wording are provisional until SHA-LIA's approved interface design is available. The product is still under development; see [known limitations](#current-limitations) before relying on it for a live operation.

## Start a workspace

1. Sign in and create or open your organization.
2. Add the categories your business uses, then add stock locations.
3. Add products with a name, category, unit, and existing or generated stock code. Existing codes remain stable if you rename a product. Add alternate codes and supplier-specific product codes when staff need to identify an item by a different reference.
4. Import product and opening-stock data from a bounded CSV or XLSX file if you are migrating. Review the preview and all warnings before committing. Category and location records must exist first. The import does not guess that two products are the same by name.
5. Invite staff from workspace membership settings. Invitation links are one-time credentials and must be shared through a private channel.

## Keep stock accurate

### Receive stock

For a planned supplier delivery, a manager can create and approve a purchase order. Staff can then enter a partial or complete receipt. Receipt writes increase stock at the selected location and keep a durable receipt record. Purchase order approval does not change stock, and the system does not send the order to the supplier.

For stock that did not arrive through a purchase order, record a receive transaction with its location, quantity, and reason.

### Transfer, issue, or adjust stock

Use a stock transaction to transfer, issue, receive, or adjust quantities. Available stock reflects physical on-hand stock less open customer-order reservations. The application rechecks stock on the server when saving and records the movement in the ledger. A physical count can set the actual on-hand quantity only if the balance still matches the quantity the operator reviewed.

### Count stock

Start a stocktake for one location. The application captures a baseline for its active products. Staff can scan or enter counts, save a downloaded CSV worksheet for offline counting, and upload the completed worksheet. The system flags changes made after the baseline; operators can refresh to a new count rather than overwriting that warning. A manager posts the reviewed variance through the stock ledger; it does not post until a manager selects **Post stocktake**.

## Handle customers and sales

1. Add or import a customer.
2. Create a quote. Quotes do not reserve or deduct stock.
3. Accept or convert the quote to a sales order, or create an order directly. Orders reserve stock if sufficient stock is available.
4. Review the live picking list and dispatch all or part of the order. Each successful dispatch reduces stock and creates a durable delivery note with the actual dispatched lines.
5. Record a physical return against quantities already dispatched. A manager reviews the goods and chooses how much inspected stock can return to sellable inventory.

Customer confirmations, picking lists, delivery notes, quotes, and purchase orders can be printed or saved as PDF by the browser. Sending email and issuing invoices, refunds, or credits are not available.

## Replenish stock

Managers can set reorder points and target stock levels per product and location. The system calculates advisory suggestions using current on-hand stock, customer reservations, and unreceived quantities on approved purchase orders. It can prefill an editable purchase-order draft for selected suggestions.

The suggestion is a deterministic rule calculation, not an AI forecast. A human must review and approve a purchase order. No supplier commitment or message is created automatically. Alerts appear in the application; there is no scheduled email or background notification service.

## Review activity and export data

The operations report shows stock by location, movement activity, sales fulfillment, replenishment suggestions, approved inbound stock, quotes, order status, and products with positive stock and no issue in the selected period. Quantities are grouped by the product's currently configured unit. Historical quantity rows do not store a unit snapshot, so earlier product unit changes cannot be reconstructed.

CSV exports are available for products, customers, suppliers, the operations report, stock movement history, quotes, orders, purchase orders, delivery notes, returns, and workspace membership/invitation status. Product export includes supplier product references. Exports do not recreate a prior workspace, restore account passwords, or import historical commercial records back into the application.

## What the system does automatically

- Generates a stock code for a new product when one is not supplied and keeps that code stable across product renames.
- Resolves exact primary, alternate, and matching supplier-specific codes in supported search and scan workflows.
- Calculates on-hand, reserved, and available stock and checks stock constraints when orders and movements are saved.
- Captures ledger-backed receipts, issues, transfers, adjustments, dispatches, returns, and stocktake variances.
- Recalculates replenishment suggestions when stock, reservations, and approved inbound quantities change.
- Flags stock with no recorded issue in the chosen report period for human review.

It does not autonomously place orders, message customers or suppliers, forecast demand, or depend on an AI service.

## Current limitations

- Public registration, verified email, password recovery, automated invitation delivery, subscriptions, billing, tax/currency setup, invoicing, payments, refunds, credits, and supplier returns are not implemented.
- Saved sales and purchase records can be exported, but there is no commercial-record import or full tenant round trip. Dispatch details from before durable delivery notes were introduced cannot be reconstructed.
- Scanning and printed QR label quality need validation on supported mobile browsers and representative customer printers. Offline stocktaking is handled through CSV worksheets, not a native offline app.
- Product units can currently be changed after quantity history exists. Historical quantity rows use the current product unit and do not reveal earlier unit changes; treat cross-period quantities cautiously if product units were edited.
- The interface is provisional and has not completed a formal accessibility/usability audit. Production hosting, backups, monitoring, load testing, security review, and restore procedures remain open.

For engineering status and release blockers, see [PROGRESS.md](PROGRESS.md), [requirements.md](requirements.md), and [architecture.md](architecture.md).
