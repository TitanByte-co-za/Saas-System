# Decision 0013: Queue open customer enquiries for managers

The operational dashboard already derives bounded action tasks from draft quotes and purchase orders, returns awaiting inspection, open sales orders, stocktakes, and replenishment rules. The new customer enquiry workflow did not feed this queue, so an open enquiry required a manager to remember to visit the Enquiries module.

Provide a read-only helper that returns up to eight active, tenant-owned enquiries in `new` or `in_progress` state. High-priority enquiries sort first, followed by oldest-created entries. Each task links directly to the tenant-filtered enquiry detail route. Closed and quoted enquiries naturally leave the queue as their workflow status changes. The dashboard caller must expose these rows only to existing commerce-management roles.

This helper performs no writes and sends no messages. It depends on the existing enquiry record and role model, requires no schema change or worker, and cannot bypass customer-response or quote approval steps. The queue is an internal reminder; outbound customer communication remains a separate provider and policy decision.
