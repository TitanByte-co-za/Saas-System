FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN --mount=type=secret,id=pip_ca,target=/run/secrets/pip-ca,required=false \
    if [ -f /run/secrets/pip-ca ]; then \
      cat /etc/ssl/certs/ca-certificates.crt /run/secrets/pip-ca > /tmp/pip-ca.pem \
      && python -m pip install --cert /tmp/pip-ca.pem -r requirements.txt \
      && rm /tmp/pip-ca.pem; \
    else \
      python -m pip install -r requirements.txt; \
    fi

COPY --chown=10001:10001 . /app

# Static collection needs valid settings, but it does not connect to the database.
# This build-only configuration is replaced by the operator's runtime environment.
RUN DJANGO_DEBUG=0 \
    DJANGO_SECRET_KEY=container-static-build-only-abcdefghijklmnopqrstuvwxyz0123456789 \
    DATABASE_URL=postgresql://static-build:unused@127.0.0.1:5432/static-build \
    python manage.py collectstatic --noinput \
    && chown -R 10001:10001 /app/staticfiles

USER 10001:10001
EXPOSE 8000

CMD ["sh", "-c", "exec gunicorn stocksystem.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers ${WEB_CONCURRENCY:-2} --timeout ${GUNICORN_TIMEOUT:-60} --access-logfile - --access-logformat '%(t)s %(m)s %(s)s %(D)s %(b)s' --error-logfile -"]
