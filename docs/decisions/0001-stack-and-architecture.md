# ADR 0001: Provisional stack and application shape

- **Status:** Accepted provisionally
- **Date:** 2026-05-22

## Context

The repository was a README-only skeleton. The product owner has not approved a technology stack, and hosting and commercial decisions are open. The first implementation needs authentication, a relational data model, tenant scoping, migrations, and transactional inventory operations without unnecessary infrastructure.

## Decision

Use Python 3.12 and Django 5.2 LTS as a modular monolith. Use PostgreSQL for hosted environments and SQLite for developer onboarding and fast isolated tests. Use server-rendered Django templates for the initial UI. Keep modules separated by Django apps as the product grows. This is provisional until the owner supplies an approved stack.

## Reasons and trade-offs

Django provides mature sessions, password hashing, CSRF protection, migrations, ORM transactions, forms, and admin in one deployable application. A monolith avoids distributed transaction and deployment complexity for the first inventory ledger. PostgreSQL supports strong relational constraints and concurrent transactions. SQLite lowers local setup cost but is not evidence of PostgreSQL concurrency behavior. Server-rendered pages keep the first workflow simple; they do not constrain future integration APIs.

The interface uses deliberately modest provisional styling. SHA-LIA retains ownership of visual identity and final UI/UX. The Django admin is an operator tool, not the customer application.

## Consequences and follow-up

- Add PostgreSQL-backed concurrency and migration validation before production readiness.
- Keep tenant authorization in server-side query/service boundaries and test cross-tenant denial.
- Configure `DJANGO_SECRET_KEY`, HTTPS, secure cookies, allowed hosts, database credentials, static assets, backups, and observability in the eventual hosting environment.
- Do not add live billing, prices, a hosting vendor, or production deployment without approval.
- Revisit this ADR when approved stack or hosting choices arrive.
