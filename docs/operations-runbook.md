# TitanByte StockSystem operations runbook template

This is a host-neutral preparation document. It is not an approved production procedure and has not been exercised against a production provider. The owner and selected host must fill in the provider-specific values, assign operational owners, and rehearse the steps on an isolated staging database before launch.

## Release sequence

1. Pin the reviewed image digest and record the application revision, schema migration plan, and rollback owner.
2. Confirm the host's HTTPS ingress, proxy trust configuration, allowed hosts, CSRF origins, database TLS, secrets, and HSTS policy. Run `python manage.py check --deploy` using the protected runtime environment and resolve every warning through the approved TLS/domain policy.
3. Take a verified pre-release database backup using the selected host's backup mechanism. Confirm that the backup is encrypted, access-restricted, and outside the application container and repository.
4. Run `python manage.py migrate --plan` to review schema effects, then run `python manage.py migrate --noinput` once as a release operation. Web startup does not run migrations.
5. Start the pinned web image and verify `/health/live/`, `/health/ready/`, sign-in, and static assets through the real trusted ingress. Confirm application logs do not expose tokens, credentials, or sensitive request content.
6. Keep email, payments, scheduled tasks, signup, recovery, and email-change features disabled until each separate provider, policy, monitoring, and operational owner is approved and verified.

See [deployment.md](deployment.md) for container commands and [launch-decisions.md](launch-decisions.md) for outstanding owner decisions.

## Database backup and restore preparation

The final mechanism must be chosen with the host. Prefer provider-native encrypted backups with documented retention and point-in-time recovery when available. A portable PostgreSQL logical backup is also possible using a protected libpq service file and password file, so credentials do not appear in shell history or process arguments:

```sh
export PGSERVICEFILE=/secure/path/pg_service.conf
export PGPASSFILE=/secure/path/pgpass
export PGSERVICE=titanbyte-production
pg_dump --format=custom --no-owner --no-privileges \
  --file=/secure/backup/path/titanbyte-YYYYMMDDTHHMMSSZ.dump
sha256sum /secure/backup/path/titanbyte-YYYYMMDDTHHMMSSZ.dump
```

The secret-bearing service and password files must be provisioned by the selected operator, permission-restricted, and excluded from the repository, image, archive, and logs. Store the encrypted backup in the approved region and retention system. A local checksum detects file corruption but does not prove recoverability.

Restore only into a newly created, isolated recovery database using a separate protected service name. Do not target production or a shared database for a rehearsal:

```sh
export PGRESTORE_SERVICE=titanbyte-restore-rehearsal
pg_restore --exit-on-error --no-owner --no-privileges \
  --dbname="service=$PGRESTORE_SERVICE" \
  /secure/backup/path/titanbyte-YYYYMMDDTHHMMSSZ.dump
```

The `pg_restore` target must resolve to a disposable database whose identity has been verified out-of-band. Confirm expected schema and record counts, run Django checks and representative read-only workflows, verify readiness through an isolated ingress, and record actual restore time and data-loss point. This document does not claim that backups, restore, point-in-time recovery, rollback, or recovery objectives have been tested.

## Scheduled commands

No scheduler is configured. Do not run these jobs until an owner approves cadence, environment, failure alerting, and a responsible operator. Run each command as a one-off task using the same pinned application image and protected runtime configuration:

- `reconcile_reorder_alerts`
- `prepare_preferred_reorder_drafts`
- `reconcile_subscription_lifecycle`
- `send_approved_outbound_messages` and `recover_stale_outbound_messages` only after outbound email is deliberately enabled and monitored
- `purge_expired_party_imports`, `purge_expired_password_reset_throttles`, `expire_quote_history_previews`, and `expire_sales_order_previews`

The reorder and preferred-supplier commands create or reconcile internal review work only; subscription reconciliation does not charge. Outbound message sending is an external side effect and must remain disabled until delivery provider, recipient policy, failure handling, and audit monitoring are configured. An ambiguous email delivery is not automatically resent.

## Incident notes

- Preserve the application image digest, revision, UTC timestamps, database migration state, and affected workspace identifiers. Avoid collecting credentials or full customer message bodies into issue reports.
- For suspected tenant isolation, data integrity, or duplicate delivery incidents, pause the affected feature or job, preserve evidence, and follow the host's approved incident and privacy process.
- Do not roll migrations backward or restore over production until the owner approves the exact target, data-loss scope, and recovery point.
- Keep legal, privacy, tax, availability, payment, and accessibility claims within the evidence recorded in the completion register.
