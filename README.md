# TitanByte StockSystem

TitanByte StockSystem is a modular inventory and business operations SaaS. The project began from a README-only repository, so the initial stack remains provisional: Django 5.2 LTS, PostgreSQL in hosted environments, and SQLite for local development. SHA-LIA's visual designs were not included; the interface is functional and provisional.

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

Open `http://127.0.0.1:8000/`. Sign in, create an organization, then add a category, product, and stock location. Stock workflows include location-specific stocktakes with audited variance posting, live rule-based replenishment suggestions, inspected customer returns, and approved-inbound quantities. Commercial workflows include customer/supplier management, quotes, sales orders, dispatch, purchase orders, and receipts. The operations report summarizes location stock, movement history, order and quote activity, and approved inbound quantities. Reorder suggestions are advisory; people still review and approve purchases. See `docs/` for decisions, requirements, threat model, progress, and known limitations.

For step-by-step business workflows and a plain-language description of automation, read the [user guide](docs/user-guide.md).

Set `DATABASE_URL` to a PostgreSQL URL to use PostgreSQL. `DJANGO_DEBUG` defaults to off; explicitly set it to `1` for local development. Set `DJANGO_SECRET_KEY` to a private random value outside local development. Production startup refuses the development secret and SQLite database and defaults PostgreSQL TLS to hostname-verified `verify-full`. Configure `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS` for the deployed domains. Only set `DJANGO_TRUST_PROXY_SSL_HEADER=1` when a trusted ingress strips and rewrites `X-Forwarded-Proto`. HSTS is intentionally unset until the hosting domain and HTTPS setup are approved. Public signup is disabled outside development until email verification and signup abuse controls exist. Owners can create one-time invitation links, but sending them requires a separate trusted channel. Login failures are throttled, but the rate-limit identity still needs validation against the eventual trusted proxy. Never use production data or credentials in local development.

## Checks

```sh
DJANGO_DEBUG=1 python manage.py check
DJANGO_DEBUG=1 python manage.py test
```

The product is under active development. The current code is an initial foundation, not a complete or production-ready commercial SaaS. Pricing, payment provider, hosting, tax rules, and approved design system remain open decisions.
