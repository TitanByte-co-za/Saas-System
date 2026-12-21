# SHA-LIA frontend handover

## Reference and scope

The user selected the TitanByte StockSystem screenshot as the primary layout reference. This handover records the functional frontend structure currently in the repository. SHA-LIA owns final branding, visual refinement, and the approved UI/UX direction. The present palette, typography, icon treatment, and responsive details are provisional.

## Shared application shell

`templates/base.html` provides the authenticated app shell and public-page header. The authenticated shell includes:

- Dark, grouped navigation for workspace, sales/purchasing, stock operations, customers/suppliers, reports, portability, and role-gated team administration.
- A utility bar with tenant-scoped POST search, organization switching, a replenishment link, and account/sign-out controls.
- Current route indication, keyboard skip link, explicit accessible labels, and a mobile layout with horizontally scrollable navigation and wrapping utility controls.
- Organization changes now require an explicit **Switch** submission instead of submitting as soon as a selection changes. Error messages use an alert announcement; ordinary status messages use polite status announcements.

`static/app.css` contains the shared styles and responsive breakpoints. Use CSS classes from this file where practical; replace provisional brand tokens, logo treatment, and aesthetic details through SHA-LIA's normal visual process.

## Workspace dashboard

`templates/dashboard.html` is the current task-first landing page. It keeps the reference's three operational questions and displays bounded real-record queues:

1. **What do I need to do?** Draft quotes and purchase orders, open sales orders, overdue supplier delivery reviews, pending customer inspections and supplier dispatch confirmations, open stocktakes, and live replenishment suggestions, gated by existing member roles.
2. **What has TitanByte already done for me?** Persisted goods receipts, dispatch records, posted stocktakes, reviewed customer returns, and supplier return dispatches with their actual event timestamps. These records may originate from a user's action; the interface must not imply that TitanByte automatically carried them out.
3. **What are we waiting for?** Sent quotations and approved purchase orders with any unreceived lines.

Queue items open existing module workflows. Overdue supplier delivery reminders use a manager-recorded expected date on an approved purchase order and appear only while ordered quantities remain unreceived. Automatic supplier communication is not modeled and must not be implied. Metrics, setup guidance, and active replenishment alert records remain below the queues.

## Global search

The search form posts to the tenant-scoped `workspace_search` route. It searches products (including codes supported by catalogue search), customer and supplier names/contact details, and sales order, quote, and purchase order records. It returns at most eight matches per section, marks the response private/no-store, and keeps the search term out of the URL. The dedicated Product finder remains available for scanned/alternate-code lookup and location availability.

## Existing functional pages

Current navigation links lead to existing Django workflows for customer enquiries (including triage and quote conversion), quotations, sales orders, purchase orders/receipts with manager-recorded supplier expected dates, supplier returns/offers, inventory, stocktakes (including coordinated 2–20-location cycles with independent posting and offline worksheets for up to 5,000 counts under 5 MB), replenishment (including manager-triggered preferred-supplier draft grouping), stock activity, customer returns, contacts, reports, imports/exports (including staged product, purchase-order, historical quote, and unfulfilled sales-order migration), team membership/module settings, invoices/manual payment records, and reviewed customer/supplier communications. Imported sales orders remain non-reserving drafts until a manager separately checks stock and activates them. Sales order detail can prefill a customer-update email draft; this GET page does not create or send a message until the draft is saved. The outbox send gate defaults off; a bounded worker command may submit only approved messages when an operator explicitly enables delivery. Product unit controls become read-only after quantity history exists; bulk unit changes return a clear validation error if a selected product has history. Configured `products` and `members` subscription limits apply only during trial/active/grace states. The Enquiries page is functional and data-backed. An automation-rule builder is not present; do not introduce placeholder navigation for that concept.

The purchase-order list lets managers record or clear a supplier-provided expected date. Overdue reminders appear on the dashboard only while an approved purchase order still has unreceived quantities. Purchase-order CSV export and draft migration preserve this optional date; migration does not approve the draft or contact a supplier.

## Handoff constraints

- Keep server-rendered data and existing tenant/role authorization in place when refining presentation.
- Preserve CSRF-protected POST actions and the POST search behavior. Do not move personal search terms into GET query strings.
- Keep action labels truthful about what a click does and whether the app or a person performed the underlying work.
- Preserve responsive behavior, keyboard access, visible focus, semantic headings, and reduced-motion support as styling changes are made.
- Check the functional test suite after template or navigation changes. This repository remains under active development; the frontend has not yet had a full accessibility/usability audit or final SHA-LIA sign-off.
