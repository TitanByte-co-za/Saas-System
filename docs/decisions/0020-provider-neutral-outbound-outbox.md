# Decision 0020: Keep outbound email reviewed, durable, and opt-in

## Context

Customers and suppliers need a place to prepare operational messages, but the owner has not selected a sender/provider, delivery policy, or consent/opt-out rules. Engineering must not activate paid service or send real messages without that approval.

## Decision

- Add an industry-neutral communications module with tenant-scoped customer/supplier plain-text message drafts.
- Snapshot recipient name/address from the selected active tenant party at draft creation. If the contact is archived or its email changes before approval/send, stop and require a fresh draft for review.
- Require a manager/admin/owner to approve each message and record a stated contact basis. This is an operator assertion; it is not proof of consent or legal permission.
- Sending requires the separate `DJANGO_OUTBOUND_EMAIL_ENABLED=1` runtime opt-in. It defaults off. In production, the app also requires an explicit delivery-capable backend and sender; SMTP requires TLS or SSL. `DJANGO_EMAIL_TIMEOUT` defaults to 10 seconds and must be positive. The only test backend allowed in this task is local-memory email under explicit test overrides.
- Store attempts and limited failure categories without logging message bodies, recipient addresses, or provider exception text. A delivery acceptance followed by a process crash can be ambiguous. Stale attempts become `DeliveryStateUnknown`, remain unsent for automatic purposes, and are not automatically retried. A manager must inspect provider state before attempting a retry.
- Do not automatically create messages or send them from enquiry intake, quote/order changes, stock events, reorder recommendations, or supplier-offer observations. A bounded `send_approved_outbound_messages` management command can submit only already approved messages when the operator explicitly enables delivery; no host scheduler is configured. Failed and ambiguous messages are never retried automatically. Bounce handling, complaint/opt-out processing, and exactly-once provider guarantees are not included.

## Consequences

The app can prepare and review communication content without any external provider. Tests can validate behavior with Django's locmem backend. A provider, sender, per-message cost limits, legal/consent policy, unsubscribe treatment, template approval, delivery monitoring, and retry/reconciliation runbook remain launch decisions. The release must stay gated until those decisions and operational ownership are approved.
