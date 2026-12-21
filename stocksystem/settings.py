import os
from pathlib import Path
from urllib.parse import unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "local-development-only-not-for-production")
DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"
PUBLIC_SIGNUP_ENABLED = DEBUG or os.environ.get("DJANGO_PUBLIC_SIGNUP_ENABLED", "0") == "1"
PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED = os.environ.get(
    "DJANGO_PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED", "0",
) == "1"
SIGNUP_VERIFICATION_TIMEOUT = int(os.environ.get("DJANGO_SIGNUP_VERIFICATION_TIMEOUT", "86400"))
if SIGNUP_VERIFICATION_TIMEOUT <= 0:
    raise ValueError("DJANGO_SIGNUP_VERIFICATION_TIMEOUT must be a positive number of seconds")
if not DEBUG and PUBLIC_SIGNUP_ENABLED and not PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED:
    raise ValueError("Production public signup requires explicit email verification")
ACCOUNT_RECOVERY_EMAIL_ENABLED = os.environ.get("DJANGO_ACCOUNT_RECOVERY_EMAIL_ENABLED", "0") == "1"
ACCOUNT_EMAIL_CHANGE_ENABLED = DEBUG or os.environ.get("DJANGO_ACCOUNT_EMAIL_CHANGE_ENABLED", "0") == "1"
OUTBOUND_EMAIL_ENABLED = os.environ.get("DJANGO_OUTBOUND_EMAIL_ENABLED", "0") == "1"
EMAIL_BACKEND = os.environ.get(
    "DJANGO_EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend" if DEBUG else "django.core.mail.backends.smtp.EmailBackend",
)
DEFAULT_FROM_EMAIL = os.environ.get("DJANGO_DEFAULT_FROM_EMAIL", "webmaster@localhost" if DEBUG else "")
EMAIL_HOST = os.environ.get("DJANGO_EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("DJANGO_EMAIL_PORT", "587"))
EMAIL_TIMEOUT = int(os.environ.get("DJANGO_EMAIL_TIMEOUT", "10"))
EMAIL_HOST_USER = os.environ.get("DJANGO_EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("DJANGO_EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("DJANGO_EMAIL_USE_TLS", "1" if not DEBUG else "0") == "1"
EMAIL_USE_SSL = os.environ.get("DJANGO_EMAIL_USE_SSL", "0") == "1"
PASSWORD_RESET_TIMEOUT = int(os.environ.get("DJANGO_PASSWORD_RESET_TIMEOUT", "259200"))
if PASSWORD_RESET_TIMEOUT <= 0:
    raise ValueError("DJANGO_PASSWORD_RESET_TIMEOUT must be a positive number of seconds")
email_dependent_features_enabled = OUTBOUND_EMAIL_ENABLED or ACCOUNT_RECOVERY_EMAIL_ENABLED or ACCOUNT_EMAIL_CHANGE_ENABLED or (
    PUBLIC_SIGNUP_ENABLED and PUBLIC_SIGNUP_EMAIL_VERIFICATION_ENABLED
)
if not DEBUG and email_dependent_features_enabled and (
    "DJANGO_EMAIL_BACKEND" not in os.environ or not DEFAULT_FROM_EMAIL
):
    raise ValueError("Email-dependent features require an explicitly configured backend and sender address")
if not DEBUG and email_dependent_features_enabled:
    if EMAIL_BACKEND in {"django.core.mail.backends.console.EmailBackend", "django.core.mail.backends.locmem.EmailBackend", "django.core.mail.backends.dummy.EmailBackend"}:
        raise ValueError("Enabled production email features require a delivery-capable email backend")
    if EMAIL_USE_TLS and EMAIL_USE_SSL:
        raise ValueError("Email transport cannot use TLS and SSL at the same time")
    if EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend" and not EMAIL_HOST:
        raise ValueError("Enabled SMTP account features require DJANGO_EMAIL_HOST")
    if EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend" and not (EMAIL_USE_TLS or EMAIL_USE_SSL):
        raise ValueError("Enabled SMTP account features require TLS or SSL transport")
if not 1 <= EMAIL_PORT <= 65535:
    raise ValueError("DJANGO_EMAIL_PORT must be between 1 and 65535")
if EMAIL_TIMEOUT <= 0:
    raise ValueError("DJANGO_EMAIL_TIMEOUT must be a positive number of seconds")
ALLOWED_HOSTS = [host.strip() for host in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",") if host.strip()]

INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "accounts", "catalog", "inventory", "imports", "commerce", "modules", "billing", "communications",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "modules.middleware.OrganizationModuleMiddleware",
]
if not DEBUG:
    MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")
ROOT_URLCONF = "stocksystem.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [BASE_DIR / "templates"], "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request", "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages", "stocksystem.context_processors.workspace",
    ]},
}]
WSGI_APPLICATION = "stocksystem.wsgi.application"
ASGI_APPLICATION = "stocksystem.asgi.application"

database_url = os.environ.get("DATABASE_URL")
if database_url:
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError("DATABASE_URL must use PostgreSQL")
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql", "NAME": unquote(parsed.path.lstrip("/")),
        "USER": unquote(parsed.username or ""), "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "", "PORT": parsed.port or "", "CONN_MAX_AGE": 60,
        "OPTIONS": {"sslmode": os.environ.get("DATABASE_SSLMODE", "prefer" if DEBUG else "verify-full")},
    }}
else:
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db.sqlite3"}}

if not DEBUG:
    if SECRET_KEY == "local-development-only-not-for-production":
        raise ValueError("DJANGO_SECRET_KEY must be set outside development")
    if not database_url:
        raise ValueError("DATABASE_URL must point to PostgreSQL outside development")
    if len(SECRET_KEY) < 50 or len(set(SECRET_KEY)) < 5:
        raise ValueError("DJANGO_SECRET_KEY must be a long, randomly generated secret")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", "0"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_SECONDS > 0
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"
    if os.environ.get("DJANGO_TRUST_PROXY_SSL_HEADER") == "1":
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    CSRF_TRUSTED_ORIGINS = [origin.strip() for origin in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "en-za"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "Africa/Johannesburg")
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": (
        "whitenoise.storage.CompressedManifestStaticFilesStorage" if not DEBUG
        else "django.contrib.staticfiles.storage.StaticFilesStorage"
    )},
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
