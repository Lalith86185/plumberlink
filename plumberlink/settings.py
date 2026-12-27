"""
PlumberLink — Django settings for the pilot deployment.

Environment variables (all optional for local dev):
    PLUMBERLINK_SECRET_KEY   Django secret key (set a strong one in production)
    PLUMBERLINK_DEBUG        "1" (default) or "0"
    PLUMBERLINK_HOSTS        comma-separated hosts, e.g. "example.com,abc.trycloudflare.com"
    PLUMBERLINK_CSRF_ORIGINS comma-separated origins, e.g. "https://abc.trycloudflare.com"
    PLUMBERLINK_PUBLIC_URL   public base URL used inside generated QR codes
    DATABASE_URL             postgres://... to switch from SQLite to PostgreSQL
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _csv(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.environ.get(name, default).split(",") if v.strip()]


def load_dotenv_local():
    import pathlib
    env = pathlib.Path(__file__).resolve().parent.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
load_dotenv_local()
SECRET_KEY = os.environ.get("PLUMBERLINK_SECRET_KEY", "dev-only-insecure-key-change-in-production")
DEBUG = os.environ.get("PLUMBERLINK_DEBUG", "1") == "1"

ALLOWED_HOSTS = _csv("PLUMBERLINK_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = _csv("PLUMBERLINK_CSRF_ORIGINS", "")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    "core",
]

MIDDLEWARE = [
    "core.cors.CorsMiddleware",
    "core.middleware.RequestLogMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "plumberlink.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.site",
            ],
        },
    },
]

WSGI_APPLICATION = "plumberlink.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

_db_url = os.environ.get("DATABASE_URL", "")
if _db_url.startswith(("postgres://", "postgresql://")):
    # Needs: pip install "psycopg[binary]"
    from urllib.parse import urlparse

    u = urlparse(_db_url)
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": u.path.lstrip("/"),
        "USER": u.username,
        "PASSWORD": u.password,
        "HOST": u.hostname,
        "PORT": u.port or 5432,
        # Connection pooling (persistent connections + health check).
        # PgBouncer only when many workers/instances share one Postgres.
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-in"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "core" / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Public base URL baked into generated QR codes, e.g. https://xyz.trycloudflare.com
PUBLIC_BASE_URL = os.environ.get("PLUMBERLINK_PUBLIC_URL", "http://localhost:8000").rstrip("/")

LOGIN_URL = "/provider/login/"
LOGIN_REDIRECT_URL = "/provider/"
LOGOUT_REDIRECT_URL = "/"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Password hashing: Argon2id first (argon2-cffi in requirements),
# PBKDF2 kept so existing password hashes still verify and are upgraded
# to Argon2id automatically on next successful login.
try:
    import argon2  # noqa: F401
    PASSWORD_HASHERS = [
        "django.contrib.auth.hashers.Argon2PasswordHasher",
        "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    ]
except ImportError:  # local env without the package yet
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.PBKDF2PasswordHasher"]

# --- Cache: in-process today (categories/localities + rate limits).
# Point this at Redis when traffic needs shared cache across workers;
# no application code changes needed (see PRODUCTION_READY_32.md).
CACHES = {"default": {
    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
    "OPTIONS": {"MAX_ENTRIES": 2000},
}}

# --- Structured logs to stdout (Render captures them). One JSON line per
# API request from core.middleware; no bodies/phone numbers/tokens.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler",
                             "formatter": "plain"}},
    "loggers": {
        "nammawork.request": {"handlers": ["console"], "level": "INFO",
                              "propagate": False},
        "django.request": {"handlers": ["console"], "level": "WARNING",
                           "propagate": False},
    },
}

# Upload guardrails (Aadhaar/work photos): reject oversized bodies early.
DATA_UPLOAD_MAX_MEMORY_SIZE = 8 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 8 * 1024 * 1024

# Static frontend (liveblog365) calls API cross-origin with credentials.
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = False  # frontend JS may need to read it; SameSite+Secure below
if not DEBUG:
    SESSION_COOKIE_SAMESITE = "None"
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SAMESITE = "None"
    CSRF_COOKIE_SECURE = True
    # Behind Render's HTTPS proxy.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = os.environ.get("PLUMBERLINK_SSL_REDIRECT", "1") == "1"
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    X_FRAME_OPTIONS = "DENY"

# Feature flags: comma-separated env, e.g. NAMMAWORK_FLAGS=upi_manual,ai_call
# Default on: upi_manual. Turn a feature off in Render env without a deploy
# of new code (restart only). Checked via core.flags.enabled().
FEATURE_FLAGS = {f.strip() for f in os.environ.get(
    "NAMMAWORK_FLAGS", "upi_manual").split(",") if f.strip()}

# --- Email (worker email-OTP verification). No SMTP env = email OTP
# endpoint returns 503 "not configured" and never fakes verification.
# Set in Render env: EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER,
# EMAIL_HOST_PASSWORD, DEFAULT_FROM_EMAIL (EMAIL_USE_TLS=1 default).
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587") or 587)
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "0") == "1"
DEFAULT_FROM_EMAIL = os.environ.get(
    "DEFAULT_FROM_EMAIL", EMAIL_HOST_USER or "FastFix <no-reply@fast-fix.in>")
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
