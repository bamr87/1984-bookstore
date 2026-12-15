"""Django settings, built once from the shop's typed settings (``bookstore.conf``). Change a value by
setting its environment variable (``.env.example``), never by editing this file per machine."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import dj_database_url
from django.utils.csp import CSP

from . import NAME, __version__, conf

SHOP = conf.get()
BASE_DIR = Path(__file__).resolve().parent
PRODUCTION = SHOP.production
TESTING = SHOP.app_env == "test"

SECRET_KEY = SHOP.secret_key
SECRET_KEY_FALLBACKS = list(SHOP.secret_key_fallbacks)
DEBUG = SHOP.debug
ALLOWED_HOSTS = list(SHOP.allowed_hosts)
CSRF_TRUSTED_ORIGINS = [SHOP.site_url] if SHOP.site_url.startswith("https://") else []

INSTALLED_APPS = [
    "bookstore.accounts",     # first: its registration/ templates win over the admin's of the same name
    "bookstore.storefront",   # before allauth: its allauth/layouts templates put the sign-in pages in the shop's frame
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "django.contrib.sitemaps",
    "django.contrib.humanize",
    "rest_framework",
    "drf_spectacular",
    "django_filters",
    "django_typer",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "bookstore.core",
    "bookstore.catalog",
    "bookstore.inventory",
    "bookstore.sales",
    "bookstore.channels",
    "bookstore.intake",
    "bookstore.enrich",
    "bookstore.market",
    "bookstore.library",
    "bookstore.analytics",
    "bookstore.staff",
]

MIDDLEWARE = [
    "bookstore.core.middleware.RequestIdMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "bookstore.storefront.accounts.StaffMfaMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "bookstore.core.middleware.SecurityHeadersMiddleware",
    "bookstore.core.middleware.CorsMiddleware",
]

ROOT_URLCONF = "bookstore.urls"
WSGI_APPLICATION = "bookstore.wsgi.application"
ASGI_APPLICATION = "bookstore.asgi.application"
AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/account/"   # staff go to /staff/ (storefront.accounts.AccountAdapter)
CSRF_FAILURE_VIEW = "bookstore.storefront.views.csrf_failure"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.template.context_processors.csp",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "bookstore.core.context.shop",
                "bookstore.storefront.context.store",
            ],
        },
    },
]

# -- data ----------------------------------------------------------------------------------------------
DATABASES = {"default": dj_database_url.parse(SHOP.database_url, conn_max_age=60, conn_health_checks=True)}
DATABASES["default"]["ATOMIC_REQUESTS"] = False   # services open their own transactions, with row locks where stock moves
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

if SHOP.redis_url:
    CACHES = {"default": {"BACKEND": "django_redis.cache.RedisCache", "LOCATION": SHOP.redis_url, "KEY_PREFIX": "bookstore"}}
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "bookstore"}}
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"

# -- tasks (Celery on Redis; in-process when there is no Redis, as in tests and a laptop) --------------
CELERY_BROKER_URL = SHOP.redis_url or "memory://"
CELERY_RESULT_BACKEND = None
CELERY_TASK_ALWAYS_EAGER = not SHOP.redis_url
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULE = {
    "release-expired-holds": {"task": "sales.release_expired_holds", "schedule": 60.0},
    # The sales channels (docs/sales-channels.md): orders polled from eBay and AbeBooks, and every channel
    # reconciled with the shop's stock (Biblio's file is sent then, when something changed).
    "channels-poll-orders": {"task": "channels.poll_orders", "schedule": 5 * 60.0},
    "channels-reconcile": {"task": "channels.reconcile_all", "schedule": 15 * 60.0},
}

# -- passwords and accounts ----------------------------------------------------------------------------
# Everyone signs in by email through allauth: customers sign up and verify their address before the first
# sign-in; staff accounts are made by the owner (their address counts as verified). With BOOKSTORE_STAFF_MFA,
# staff need an authenticator app (TOTP) before the workbench, the admin or the API by session will open.
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
ACCOUNT_ADAPTER = "bookstore.storefront.accounts.AccountAdapter"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = True
ACCOUNT_CONFIRM_EMAIL_ON_GET = False          # a mail scanner following the link must not confirm it
ACCOUNT_LOGOUT_ON_GET = False
ACCOUNT_LOGOUT_REDIRECT_URL = "/"
ACCOUNT_EMAIL_SUBJECT_PREFIX = f"{NAME}: "
ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https" if SHOP.site_url.startswith("https://") else "http"
ACCOUNT_SESSION_REMEMBER = None               # the sign-in form asks
MFA_SUPPORTED_TYPES = ["totp", "recovery_codes"]
MFA_TOTP_ISSUER = NAME
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
if TESTING:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]   # speed in tests only

# -- i18n, static, media -------------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = SHOP.static_root
MEDIA_URL = "/media/"
MEDIA_ROOT = SHOP.media_root
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage" if PRODUCTION
                    else "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
DATA_UPLOAD_MAX_MEMORY_SIZE = 64 * 1024 * 1024   # an ocrmd export of a whole book is a few MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# -- email ---------------------------------------------------------------------------------------------
_mail = urlparse(SHOP.email_url)
if _mail.scheme in ("smtp", "smtps"):
    _options = parse_qs(_mail.query)
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = _mail.hostname or "localhost"
    EMAIL_PORT = _mail.port or (465 if _mail.scheme == "smtps" else 587)
    EMAIL_HOST_USER = unquote(_mail.username or "")
    EMAIL_HOST_PASSWORD = unquote(_mail.password or "")
    EMAIL_USE_SSL = _mail.scheme == "smtps"
    EMAIL_USE_TLS = not EMAIL_USE_SSL and _options.get("tls", ["1"])[0] not in ("0", "false")
    EMAIL_TIMEOUT = 15
elif _mail.scheme == "locmem" or TESTING:
    EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = SERVER_EMAIL = SHOP.email_from

# -- security (UPS-OPS-23) -----------------------------------------------------------------------------
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
if SHOP.behind_proxy:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True
if PRODUCTION:
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^healthz$", r"^readyz$", r"^version$"]
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 365
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = False   # preloading is a promise about the whole domain: the operator's to make
# No inline script or style anywhere: scripts carry the request's nonce, styles come from files.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, CSP.NONCE],
    "style-src": [CSP.SELF],
    # Open Library's covers redirect to the Internet Archive; Google Books' come from its own hosts.
    "img-src": [CSP.SELF, "data:", "https://covers.openlibrary.org", "https://archive.org", "https://*.archive.org",
                "https://books.google.com", "https://*.googleusercontent.com", "https://*.stripe.com"],
    "connect-src": [CSP.SELF],
    "frame-src": [CSP.SELF, "https://js.stripe.com", "https://checkout.stripe.com"],
    "form-action": [CSP.SELF, "https://checkout.stripe.com"],
    "frame-ancestors": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "object-src": [CSP.NONE],
}

# -- the API -------------------------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "bookstore.accounts.auth.ApiKeyAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["bookstore.accounts.permissions.IsStaff"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
    ],
    "EXCEPTION_HANDLER": "bookstore.core.errors.exception_handler",
    "DEFAULT_SCHEMA_CLASS": "bookstore.core.schema.AutoSchema",
    "DEFAULT_THROTTLE_RATES": {"public": "120/min", "ask": "10/hour", "login": "10/min"},
    "UNAUTHENTICATED_USER": "django.contrib.auth.models.AnonymousUser",
}
SPECTACULAR_SETTINGS = {
    "TITLE": f"{NAME} API",
    "DESCRIPTION": "Catalog, inventory, intake, market, library and sales. Ids are strings; money goes in as text and comes out as *_cents.",
    "VERSION": "v1",   # the API's version, not the app's: a release must not make the committed contract stale
    "SERVE_INCLUDE_SCHEMA": False,
    "SCHEMA_PATH_PREFIX": r"/api/v1",
    "COMPONENT_SPLIT_REQUEST": True,
    "SORT_OPERATIONS": False,
}

# -- logging (UPS-OPS-10, UPS-OPS-12) ------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"request_id": {"()": "bookstore.core.logs.RequestIdFilter"}},
    "formatters": {
        "json": {"()": "bookstore.core.logs.JsonFormatter"},
        "text": {"()": "bookstore.core.logs.RedactingFormatter", "format": "%(asctime)s %(levelname)s %(name)s: %(message)s"},
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": SHOP.log_format, "filters": ["request_id"]}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "bookstore": {"handlers": ["console"], "level": SHOP.log_level, "propagate": False},
        "django": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "celery": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}

if SHOP.sentry_dsn and not TESTING:   # UPS-OPS-13
    import sentry_sdk

    sentry_sdk.init(dsn=SHOP.sentry_dsn, release=f"{__version__}+{SHOP.git_sha or 'dev'}", environment=SHOP.app_env,
                    send_default_pii=False, traces_sample_rate=0.0)
