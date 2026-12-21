# Provider-neutral deployment preparation

The repository includes a production container build, but no hosting provider, database service, domain, reverse proxy, TLS ingress, scheduler, monitoring, or backup service is selected. Building this image does not deploy or publish it. Review [`launch-decisions.md`](launch-decisions.md) and complete the host-specific settings there before operating a public service.

## Container image

The `Dockerfile` pins the Python 3.12 slim Bookworm base by digest and installs exact direct and transitive Python package versions from `requirements.txt`. It collects compressed, hashed static files at image build time. Production requests use WhiteNoise; development and Django test settings use ordinary `StaticFilesStorage`, so test client rendering does not require a collected manifest. The application runs as UID/GID `10001`, writes logs to stdout/stderr, and expects PostgreSQL. Gunicorn access logs deliberately omit the request path so invitation, signup-verification and password-reset bearer tokens cannot be logged from their URLs by the app server. Static files are part of the image; no writable static volume is required.

Build locally:

```sh
docker build --tag titanbyte-stocksystem:local .
```

On a build network that intercepts TLS, provide that build environment's trusted public CA certificate as a BuildKit secret rather than disabling certificate checks or copying the CA into the image:

```sh
docker build --secret id=pip_ca,src=/secure/path/build-network-ca.crt \
  --tag titanbyte-stocksystem:local .
```

The optional secret is used only while pip downloads dependencies and is not copied into the resulting image.

Set runtime variables using the selected host's secret/environment bindings. Required values include a strong random `DJANGO_SECRET_KEY`, a PostgreSQL `DATABASE_URL`, and `DJANGO_ALLOWED_HOSTS`. Set `DJANGO_CSRF_TRUSTED_ORIGINS` to approved HTTPS origins. The default production database TLS mode is `verify-full`; use the database provider's documented CA/SSL configuration if its certificate chain requires a CA bundle. If and only if a trusted ingress strips and rewrites `X-Forwarded-Proto`, set `DJANGO_TRUST_PROXY_SSL_HEADER=1`. Do not enable it for a proxy that clients can bypass or that forwards client-supplied values unchanged.

Example run (replace the env file path with a protected operator-managed file; do not commit credentials):

```sh
docker run --rm --name stocksystem-web \
  --env-file /secure/path/stocksystem-runtime.env \
  --publish 8000:8000 \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m \
  --cap-drop ALL --security-opt no-new-privileges \
  --env WEB_CONCURRENCY=2 \
  titanbyte-stocksystem:local
```

`WEB_CONCURRENCY` defaults to 2 and `GUNICORN_TIMEOUT` defaults to 60 seconds. Tune both to measured memory, CPU, and request behavior on the selected host. The image process listens on `0.0.0.0:$PORT`, defaulting to port 8000. It does not run `migrate` during web startup.

## Explicit release operations

Run a deployment check using the same protected runtime environment before starting the web process:

```sh
docker run --rm --env-file /secure/path/stocksystem-runtime.env \
  titanbyte-stocksystem:local python manage.py check --deploy
```

Review any HSTS warning against the approved HTTPS/domain policy before setting `DJANGO_HSTS_SECONDS`. Production security settings already require a non-development secret and PostgreSQL, enforce HTTPS redirects and secure cookies, and leave proxy trust opt-in.

Apply migrations as a one-off release command, once per schema change and before deploying web processes that require the new schema:

```sh
docker run --rm --env-file /secure/path/stocksystem-runtime.env \
  titanbyte-stocksystem:local python manage.py migrate --noinput
```

After the migration succeeds, start/restart the web service using the image. Web startup itself only starts Gunicorn. Rollback, backups, migration recovery, and release sequencing require the selected host's runbook and approved restore objectives; this repository does not claim those operations are verified.

## Health probes

The existing data-free `GET /health/live/` endpoint checks that the application process responds. `GET /health/ready/` checks database readiness and returns a generic unavailable response when the database cannot be reached. Both avoid exposing internal data. Configure the selected host's health probes against these paths through its approved HTTPS ingress. The deployment layer must preserve the trusted HTTPS proxy signal where configured. No Docker `HEALTHCHECK` is embedded because an internal HTTP probe would conflict with Django's production HTTPS redirect unless host-specific proxy/health behavior were assumed.

The probes do not establish monitoring, alert delivery, availability targets, backups, or recovery evidence. Those remain owner/host decisions.
