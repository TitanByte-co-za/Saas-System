# TitanByte StockSystem

TitanByte StockSystem is a modular, tenant-aware inventory and business operations SaaS built with Django 5.2, PostgreSQL in hosted environments, and SQLite for local development. Its core workflows are deterministic and do not depend on a paid AI model or external AI API. The user-selected TitanByte interface screenshot is the primary structural reference; final SHA-LIA visual refinement remains pending.

## Run locally

```sh
python3 -m venv .venv
. .venv/bin/activate
export DJANGO_DEBUG=1
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Open `http://127.0.0.1:8000/`. Sign in, create an organization, then add a category, product, and stock location. Stock workflows include exact-code cross-referencing, QR labels and browser scanning, location-specific stocktakes with audited variance posting, rule-based replenishment suggestions, inspected customer returns, and approved-inbound quantities. Commercial workflows include customer/supplier management, enquiries, quotes, sales orders, dispatch, purchase orders, receipts, invoice drafts, and manual payment records. Managers can record a supplier delivery estimate, and the task-first dashboard surfaces overdue open deliveries and aged sent quotes for review. PO export and staged migration preserve optional delivery estimates. The operations report summarizes location stock, movement history, order and quote activity, and approved inbound quantities. Reorder suggestions are advisory; people still review and approve purchases. Email drafts and approved-message dispatch are available behind explicit gates, but no provider or scheduler is configured. Data-free `/health/live/` and `/health/ready/` probes are available for a future host; they do not establish monitoring or an uptime guarantee. See `docs/` for decisions, requirements, threat model, progress, and known limitations.

For step-by-step business workflows and a plain-language description of automation, read the [user guide](docs/user-guide.md). SHA-LIA can review the [frontend handover](docs/sha-lia-frontend-handover.md) for the current shell, operational queues, search behavior, and design integration constraints. Owner decisions needed for launch are consolidated in [launch-decisions.md](docs/launch-decisions.md).

Provider-neutral container build/run preparation and explicit migration/health-check operations are documented in the [deployment preparation guide](docs/deployment.md). A host-neutral [operations runbook template](docs/operations-runbook.md) records release, backup, restore-rehearsal, and scheduled-job steps without implying they have been exercised on a host. No host or production deployment is selected or configured.

Set `DATABASE_URL` to a PostgreSQL URL to use PostgreSQL. `DJANGO_DEBUG` defaults to off; explicitly set it to `1` for local development. Set `DJANGO_SECRET_KEY` to a private random value outside local development. Production startup refuses the development secret and SQLite database and defaults PostgreSQL TLS to hostname-verified `verify-full`. Configure `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS` for the deployed domains. Only set `DJANGO_TRUST_PROXY_SSL_HEADER=1` when a trusted ingress strips and rewrites `X-Forwarded-Proto`. HSTS is intentionally unset until the hosting domain and HTTPS setup are approved. Public signup is disabled outside development by default. To opt in after choosing an email provider, explicitly set `DJANGO_PUBLIC_SIGNUP_ENABLED=1` and `DJANGO_PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED=1`. Startup refuses public signup if email verification is not enabled or the selected email backend/sender configuration is not delivery-capable. `DJANGO_SIGNUP_VERIFICATION_TIMEOUT` defaults to 86400 seconds. Verified signup creates no account or workspace until the emailed one-time link is deliberately confirmed by POST; pending password hashes are cleared on use and expired records are removable with `purge_expired_password_reset_throttles`. Owners can create one-time invitation links, but sending them requires a separate trusted channel. Self-service password recovery is independently disabled until an operator enables it with `DJANGO_ACCOUNT_RECOVERY_EMAIL_ENABLED=1`. For either feature, set `DJANGO_EMAIL_BACKEND` and `DJANGO_DEFAULT_FROM_EMAIL`; for Django's SMTP backend also configure `DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT`, `DJANGO_EMAIL_USE_TLS` or `DJANGO_EMAIL_USE_SSL`, and (when required) `DJANGO_EMAIL_HOST_USER` / `DJANGO_EMAIL_HOST_PASSWORD` using secret bindings. Console, locmem, and dummy backends are rejected for enabled production account email. No provider is configured or activated by this project. Reset and signup tokens are hashed at rest, throttled per email/IP, expiring and single-use. Signup verification links are no-store/no-referrer; deployment ingress must redact bearer-token paths from access logs. Login failures are throttled, but rate-limit identity still needs validation against the eventual trusted proxy. Never use production data or credentials in local development.

## Checks

```sh
DJANGO_DEBUG=1 python manage.py check
DJANGO_DEBUG=1 python manage.py test
```

The product is under active development and is not a complete or production-ready commercial SaaS. Pricing, live payment provider, hosting, tax/legal rules, email provider and delivery policy, scheduled job monitoring, accessibility/device acceptance, backup/restore evidence, and the approved final design system remain open.
