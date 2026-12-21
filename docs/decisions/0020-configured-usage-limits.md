# Decision 0020: Enforce the first configured workspace limits

## Context

The subscription plan model already stores configurable feature limits, but accepting arbitrary JSON as effective quotas would be misleading. The application needs a small supported set with explicit semantics while preserving access for workspaces that do not have a configured paid/trial plan.

## Decision

- Support only the `products` and `members` keys as enforced non-negative integer limits.
- Enforce product limits on product creation and member limits on invitation acceptance, owner/administrator addition of an existing account, and reactivation of an existing membership.
- Apply configured limits only when the workspace has a current subscription in `trialing`, `active`, or `grace` state. Missing subscription and missing resource key mean unlimited access. Pending and past-due states do not impose these limits.
- Acquire the organization row lock and check the count in the same transaction as creating or activating the record, preventing concurrent requests from overshooting the configured cap on PostgreSQL.
- Count active products and active memberships. Archived products do not consume product capacity. A reactivated member is excluded from the already-active count before the check.
- Reject new activity when the configured limit is reached. Never delete or deactivate existing records when a plan is switched or a subscription ends.
- Treat other feature-limit keys as validated metadata only. This is not a general quota or metering system.

## Validation

SQLite regressions cover configured, absent, and archived-product cases plus owner/admin invitation/member flows. PostgreSQL concurrency regressions exercise simultaneous product creation and invitation acceptance at the cap. Results are recorded in `docs/PROGRESS.md` after integrated suite runs.

## Consequences and limits

Plan contents, prices, trial/grace policy, real billing and upgrade/downgrade commercial handling still require owner decisions. Limits are not retroactive and do not repair historical workspaces that already exceed a newly configured cap. No payment or external billing operation is performed.
