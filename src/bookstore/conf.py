"""The shop's settings, read once from the environment (and an optional ``.env``) into a typed object
(UPS-OPS-01). Django's own settings module is built from it; domain code takes a ``Settings`` argument
so a test can pass its own.

Every variable is optional in development; ``.env.example`` lists them with their defaults. Production
(``APP_ENV=production``) refuses to start without the ones it cannot guess, and names them.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

from . import SLUG, __version__

PROVIDERS = ("openlibrary", "googlebooks")
MARKET_SOURCES = ("betterworldbooks", "ebay")
APP_ENVS = ("development", "test", "production")
CHAT_PROVIDERS = ("ollama", "anthropic")
# Claude Haiku 5.5's list price per million tokens, in cents: the public Ask's default prices on Anthropic
ANTHROPIC_DEFAULT_MODEL = "claude-haiku-5-5"
ANTHROPIC_PRICE_IN, ANTHROPIC_PRICE_OUT = 10, 50
DEV_SECRET = "dev-only-not-a-secret-1984-bookstore"
SALES_CHANNELS = ("shopify", "ebay", "abebooks", "biblio")
SHOPIFY_API_VERSION = "2026-10"          # the stable quarterly Admin API version this code was written against
EBAY_BOOKS_CATEGORY = "261186"           # Books on EBAY_US
EBAY_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,80}$")   # eBay's rule for the account-deletion verification token


class ConfigError(ValueError):
    """A setting is missing or malformed; the message names the variable."""


def _read_dotenv(path: Path) -> dict[str, str]:
    """``KEY=VALUE`` lines; never executed. Values already in the environment win."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _base_price(text: str | None) -> int:
    """BOOKSTORE_BASE_PRICE ("19.84", "0" for none) as cents; unset, the shop's $19.84."""
    if text is None or not text.strip():
        return 1984
    from .core.money import parse

    cents = parse(text)
    if cents is None or cents < 0:
        raise ConfigError(f"BOOKSTORE_BASE_PRICE is not a price: {text!r}")
    return cents


def _flag(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str | None) -> tuple[str, ...]:
    return tuple(v.strip() for v in (value or "").split(",") if v.strip())


def _rate(text: str | None) -> int:
    """BOOKSTORE_POS_TAX_RATE ("8.25", a percent) as basis points (825)."""
    if text is None or not text.strip():
        return 0
    from decimal import Decimal, InvalidOperation

    try:
        rate = Decimal(text.strip().rstrip("%"))
    except InvalidOperation as exc:
        raise ConfigError(f"BOOKSTORE_POS_TAX_RATE is not a percent: {text!r}") from exc
    if not Decimal(0) <= rate < Decimal(100) or rate != rate.quantize(Decimal("0.01")):
        raise ConfigError(f"BOOKSTORE_POS_TAX_RATE must be a percent from 0 to 99.99 with at most two decimals, not {text!r}")
    return int(rate * 100)


def _dollars(name: str, text: str | None, default: int) -> int:
    """A whole amount of money in dollars ("25", "25.00") as cents; unset, ``default``."""
    if text is None or not text.strip():
        return default
    from .core.money import parse

    cents = parse(text)
    if cents is None or cents < 0:
        raise ConfigError(f"{name} is not an amount of money: {text!r}")
    return cents


def _count(name: str, text: str | None, default: int, *, low: int = 0) -> int:
    if text is None or not text.strip():
        return default
    try:
        value = int(text.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, not {text!r}") from exc
    if value < low:
        raise ConfigError(f"{name} must be at least {low}, not {value}")
    return value


def _countries(text: str | None) -> tuple[str, ...]:
    """BOOKSTORE_SHIP_COUNTRIES ("US,CA") as ISO 3166-1 alpha-2 codes; unset, the United States."""
    codes = tuple(dict.fromkeys(c.upper() for c in _list(text or "US")))
    bad = [c for c in codes if len(c) != 2 or not c.isalpha()]
    if bad or not codes:
        raise ConfigError(f"BOOKSTORE_SHIP_COUNTRIES must be two-letter country codes such as US,CA, not {text!r}")
    return codes


def _path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def _choice(env: Mapping[str, str], name: str, choices: tuple[str, ...], default: str) -> str:
    value = (env.get(name) or default).strip().lower()
    if value not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, not {value!r}")
    return value


def _shopify_domain(value: str | None) -> str | None:
    """``the-shop.myshopify.com`` (a pasted https:// or trailing slash is dropped). The Admin API answers only
    on the store's myshopify.com name, never on a custom domain."""
    if not value or not value.strip():
        return None
    domain = value.strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", domain):
        raise ConfigError(f"BOOKSTORE_SHOPIFY_STORE_DOMAIN must be the store's name.myshopify.com, not {value!r}")
    return domain


def _gid(value: str | None, kind: str, name: str) -> str | None:
    """A Shopify global id: ``gid://shopify/Location/123``; a bare number is accepted and completed."""
    if not value or not value.strip():
        return None
    value = value.strip()
    if value.isdigit():
        return f"gid://shopify/{kind}/{value}"
    if not re.fullmatch(rf"gid://shopify/{kind}/\d+", value):
        raise ConfigError(f"{name} must be a number or gid://shopify/{kind}/<number>, not {value!r}")
    return value


@dataclass(frozen=True)
class Settings:
    # -- the platform ------------------------------------------------------------------------------
    app_env: str = "development"             # APP_ENV: development | test | production
    debug: bool = False                      # BOOKSTORE_DEBUG: Django's debug pages (never in production)
    secret_key: str = DEV_SECRET             # BOOKSTORE_SECRET_KEY: required in production
    secret_key_fallbacks: tuple[str, ...] = ()   # BOOKSTORE_SECRET_KEY_FALLBACKS: keys being rotated out (sessions, API keys)
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]")
    site_url: str = "http://127.0.0.1:8040"  # BOOKSTORE_SITE_URL: the public address (links in emails, Stripe's return pages)
    database_url: str = "postgres://bookstore:bookstore@127.0.0.1:5432/bookstore"
    redis_url: str | None = None             # REDIS_URL: the cache, the task queue and rate limits; empty: in-process
    behind_proxy: bool = False               # BOOKSTORE_BEHIND_PROXY: trust X-Forwarded-Proto from the reverse proxy
    media_root: Path = Path("media")         # BOOKSTORE_MEDIA_ROOT: uploaded scans and card images
    static_root: Path = Path("staticfiles")  # BOOKSTORE_STATIC_ROOT: collectstatic's output
    email_url: str = "console://"            # BOOKSTORE_EMAIL_URL: smtp://user:pass@host:587?tls=1, or console://
    email_from: str = "1984 Bookstore <shop@localhost>"
    sentry_dsn: str | None = None
    git_sha: str | None = None
    built_at: str | None = None
    log_level: str = "INFO"
    log_format: str = "text"
    cors_origins: tuple[str, ...] = field(default_factory=tuple)
    # -- the catalog and intake ----------------------------------------------------------------------
    offline: bool = False
    user_agent: str = f"{SLUG}/{__version__}"
    providers: tuple[str, ...] = PROVIDERS
    google_books_api_key: str | None = None
    auto_accept: float = 0.88
    review_floor: float = 0.45
    request_interval: float = 1.0
    http_timeout: float = 15.0
    cache_days: int = 90
    currency: str = "USD"
    openlibrary_mirror: Path | None = None   # a file built by `bookstore mirror build`: answers Open Library questions locally
    card_images: Path | None = None          # the folder holding digitized cards' page images (pages/page-NNNN.png)
    covers_dir: Path | None = None           # local front covers ({cover id}-{size}.jpg), served at /covers/
    ocrmd_root: Path | None = None           # ocrmd's root folder: `bookstore text import --doc SLUG` finds its exports there
    # -- AI and the graph ----------------------------------------------------------------------------
    ollama_url: str | None = None            # a local Ollama for embeddings, search by meaning and questions
    embed_model: str = "nomic-embed-text"
    chat_model: str = "qwen3:8b"
    neo4j_uri: str | None = None
    neo4j_user: str = "neo4j"
    neo4j_password: str | None = None
    # -- the market ----------------------------------------------------------------------------------
    market_sources: tuple[str, ...] = ("betterworldbooks",)
    market_max_age_days: int = 30
    ebay_client_id: str | None = None        # eBay's Browse API (an application key pair from developer.ebay.com)
    ebay_client_secret: str | None = None
    ebay_marketplace: str = "EBAY_US"
    base_price_cents: int = 1984             # the shop's base price, added to every book's estimated value for its total
    # -- selling ---------------------------------------------------------------------------------------
    pos_tax_basis_points: int = 0            # BOOKSTORE_POS_TAX_RATE ("8.25" percent) as basis points: the till's sales tax
    till_hold_minutes: int = 240             # a till ticket holds its copies this long before they go back on the shelf
    checkout_hold_minutes: int = 30          # a web checkout holds its copies this long
    shop_address: tuple[str, ...] = ()       # BOOKSTORE_SHOP_ADDRESS, lines separated by "|": printed on receipts
    shop_phone: str = ""
    receipt_note: str = "Returns within 14 days with this receipt."
    # -- sales channels (docs/sales-channels.md). A channel is on only when its credentials are all set. --
    channels_paused: tuple[str, ...] = ()    # BOOKSTORE_CHANNELS_PAUSED=ebay,biblio: off without removing their keys
    shopify_store_domain: str | None = None  # the-shop.myshopify.com
    shopify_admin_token: str | None = None   # a legacy custom app's Admin API token (shpat_...); or the client pair below
    shopify_client_id: str | None = None     # a Dev Dashboard app: tokens come from the client credentials grant
    shopify_client_secret: str | None = None
    shopify_api_version: str = SHOPIFY_API_VERSION
    shopify_webhook_secret: str | None = None  # signs webhooks: the app's client secret (defaults to it)
    shopify_location_id: str | None = None   # gid://shopify/Location/123 (a bare number is accepted)
    shopify_publication_ids: tuple[str, ...] = ()  # sales channels (Online Store ...) a new product is published to
    ebay_env: str = "production"             # sandbox | production
    ebay_refresh_token: str | None = None    # the seller's OAuth refresh token (about 18 months)
    ebay_fulfillment_policy_id: str | None = None
    ebay_payment_policy_id: str | None = None
    ebay_return_policy_id: str | None = None
    ebay_merchant_location_key: str | None = None
    ebay_category_id: str = EBAY_BOOKS_CATEGORY
    ebay_verification_token: str | None = None   # marketplace account deletion: 32-80 of A-Z a-z 0-9 _ -
    ebay_notification_endpoint: str | None = None  # the exact https URL registered with eBay for those notifications
    abebooks_username: str | None = None     # the AbeBooks seller user name (client PIN)
    abebooks_api_key: str | None = None      # a classic API key, authorised for the Inventory and Order Update APIs
    biblio_host: str = "ftp.biblio.com"
    biblio_user: str | None = None
    biblio_password: str | None = None
    biblio_protocol: str = "ftps"            # ftps (FTP over TLS) | ftp (plain: the password crosses in clear) | sftp
    biblio_format: str = "tsv"               # tsv | uiee: the file uploaded to Biblio
    # -- the web store -------------------------------------------------------------------------------
    stripe_secret_key: str | None = None     # BOOKSTORE_STRIPE_SECRET_KEY (sk_live_..., or sk_test_... to try it)
    stripe_publishable_key: str | None = None
    stripe_webhook_secret: str | None = None  # whsec_...: the signing secret of the /webhooks/stripe endpoint
    stripe_tax: bool = False                 # BOOKSTORE_STRIPE_TAX: Stripe Tax works out the sales tax at checkout
    ship_countries: tuple[str, ...] = ("US",)
    staff_mfa: bool = False                  # BOOKSTORE_STAFF_MFA: staff need an authenticator app (on in production)
    # -- the public Ask ------------------------------------------------------------------------------
    chat_provider: str = "ollama"            # BOOKSTORE_CHAT_PROVIDER: who answers questions (ollama | anthropic)
    anthropic_api_key: str | None = None     # ANTHROPIC_API_KEY: an API key from the Claude Console
    ask_budget_cents: int = 1000             # BOOKSTORE_ASK_MONTHLY_BUDGET ("10" dollars): Ask rests once a month's spend reaches it
    ask_price_in: int = 0                    # cents per million tokens sent to the model
    ask_price_out: int = 0                   # cents per million tokens the model writes
    ask_limit_hour: int = 5                  # questions one client may ask in an hour
    ask_limit_day: int = 20                  # and in a day

    @property
    def checkout_open(self) -> bool:
        """The web store takes payment only once all three Stripe keys are set."""
        return bool(self.stripe_secret_key and self.stripe_publishable_key and self.stripe_webhook_secret)

    @property
    def production(self) -> bool:
        return self.app_env == "production"

    def channel_missing(self, channel: str) -> list[str]:
        """The variables a sales channel still needs; empty when it has everything."""
        need: dict[str, object] = {
            "shopify": {"BOOKSTORE_SHOPIFY_STORE_DOMAIN": self.shopify_store_domain, "BOOKSTORE_SHOPIFY_LOCATION_ID": self.shopify_location_id,
                        "BOOKSTORE_SHOPIFY_ADMIN_TOKEN (or BOOKSTORE_SHOPIFY_CLIENT_ID and _SECRET)":
                            self.shopify_admin_token or (self.shopify_client_id and self.shopify_client_secret)},
            "ebay": {"BOOKSTORE_EBAY_CLIENT_ID": self.ebay_client_id, "BOOKSTORE_EBAY_CLIENT_SECRET": self.ebay_client_secret,
                     "BOOKSTORE_EBAY_REFRESH_TOKEN": self.ebay_refresh_token,
                     "BOOKSTORE_EBAY_FULFILLMENT_POLICY_ID": self.ebay_fulfillment_policy_id,
                     "BOOKSTORE_EBAY_PAYMENT_POLICY_ID": self.ebay_payment_policy_id,
                     "BOOKSTORE_EBAY_RETURN_POLICY_ID": self.ebay_return_policy_id,
                     "BOOKSTORE_EBAY_MERCHANT_LOCATION_KEY": self.ebay_merchant_location_key},
            "abebooks": {"BOOKSTORE_ABEBOOKS_USERNAME": self.abebooks_username, "BOOKSTORE_ABEBOOKS_API_KEY": self.abebooks_api_key},
            "biblio": {"BOOKSTORE_BIBLIO_USER": self.biblio_user, "BOOKSTORE_BIBLIO_PASSWORD": self.biblio_password},
        }[channel]
        return [name for name, value in need.items() if not value]

    def channel_enabled(self, channel: str) -> bool:
        return channel in SALES_CHANNELS and channel not in self.channels_paused and not self.channel_missing(channel)

    @property
    def shopify_enabled(self) -> bool:
        return self.channel_enabled("shopify")

    @property
    def ebay_enabled(self) -> bool:
        return self.channel_enabled("ebay")

    @property
    def abebooks_enabled(self) -> bool:
        return self.channel_enabled("abebooks")

    @property
    def biblio_enabled(self) -> bool:
        return self.channel_enabled("biblio")

    @property
    def enabled_channels(self) -> tuple[str, ...]:
        return tuple(c for c in SALES_CHANNELS if self.channel_enabled(c))

    def override(self, **changes) -> "Settings":
        return replace(self, **changes)


def load_settings(env: Mapping[str, str] | None = None, dotenv: Path | None = Path(".env")) -> Settings:
    """Build Settings from ``env`` (default: ``os.environ`` over ``.env``)."""
    if env is None:
        merged = _read_dotenv(dotenv) if dotenv else {}
        merged.update(os.environ)
        env = merged
    app_env = (env.get("APP_ENV") or "development").strip().lower()
    if app_env not in APP_ENVS:
        raise ConfigError(f"APP_ENV must be one of {', '.join(APP_ENVS)}, not {app_env!r}")
    production = app_env == "production"

    providers = _list(env.get("BOOKSTORE_PROVIDERS", ",".join(PROVIDERS)))
    unknown = sorted(set(providers) - set(PROVIDERS))
    if unknown:
        raise ConfigError(f"BOOKSTORE_PROVIDERS names unknown providers: {', '.join(unknown)} (known: {', '.join(PROVIDERS)})")
    market = _list(env.get("BOOKSTORE_MARKET_SOURCES", "betterworldbooks"))
    unknown = sorted(set(market) - set(MARKET_SOURCES))
    if unknown:
        raise ConfigError(f"BOOKSTORE_MARKET_SOURCES names unknown sources: {', '.join(unknown)} (known: {', '.join(MARKET_SOURCES)})")

    missing = [name for name in ("BOOKSTORE_SECRET_KEY", "BOOKSTORE_ALLOWED_HOSTS", "BOOKSTORE_SITE_URL", "DATABASE_URL")
               if production and not env.get(name)]
    if missing:
        raise ConfigError(f"production needs {', '.join(missing)} (see .env.example)")
    secret = env.get("BOOKSTORE_SECRET_KEY") or DEV_SECRET
    if production and (secret == DEV_SECRET or len(secret) < 40):
        raise ConfigError("BOOKSTORE_SECRET_KEY must be a random string of at least 40 characters in production")
    site_url = (env.get("BOOKSTORE_SITE_URL") or "http://127.0.0.1:8040").rstrip("/")
    chat_provider = (env.get("BOOKSTORE_CHAT_PROVIDER") or "ollama").strip().lower()
    if chat_provider not in CHAT_PROVIDERS:
        raise ConfigError(f"BOOKSTORE_CHAT_PROVIDER must be one of {', '.join(CHAT_PROVIDERS)}, not {chat_provider!r}")
    on_anthropic = chat_provider == "anthropic"
    stripe_keys = ("BOOKSTORE_STRIPE_SECRET_KEY", "BOOKSTORE_STRIPE_PUBLISHABLE_KEY", "BOOKSTORE_STRIPE_WEBHOOK_SECRET")
    half_set = [name for name in stripe_keys if not env.get(name)]
    if production and 0 < len(half_set) < len(stripe_keys):
        raise ConfigError(f"the web store needs all three Stripe keys; missing {', '.join(half_set)} (see .env.example)")
    if urlparse(site_url).scheme not in ("http", "https"):
        raise ConfigError(f"BOOKSTORE_SITE_URL must be an http(s) address, not {site_url!r}")
    if production and not site_url.startswith("https://"):
        raise ConfigError("BOOKSTORE_SITE_URL must be https:// in production")

    settings = Settings(
        app_env=app_env,
        debug=_flag(env.get("BOOKSTORE_DEBUG"), default=app_env == "development") and not production,
        secret_key=secret,
        secret_key_fallbacks=_list(env.get("BOOKSTORE_SECRET_KEY_FALLBACKS")),
        allowed_hosts=_list(env.get("BOOKSTORE_ALLOWED_HOSTS")) or Settings.allowed_hosts,
        site_url=site_url,
        database_url=env.get("DATABASE_URL") or Settings.database_url,
        redis_url=env.get("REDIS_URL") or None,
        behind_proxy=_flag(env.get("BOOKSTORE_BEHIND_PROXY")),
        media_root=_path(env.get("BOOKSTORE_MEDIA_ROOT")) or Settings.media_root,
        static_root=_path(env.get("BOOKSTORE_STATIC_ROOT")) or Settings.static_root,
        email_url=env.get("BOOKSTORE_EMAIL_URL") or "console://",
        email_from=env.get("BOOKSTORE_EMAIL_FROM") or Settings.email_from,
        sentry_dsn=env.get("SENTRY_DSN") or None,
        git_sha=env.get("GIT_SHA") or None,
        built_at=env.get("BUILT_AT") or None,
        log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        log_format=(env.get("LOG_FORMAT") or ("json" if production else "text")).lower(),
        cors_origins=_list(env.get("BOOKSTORE_CORS_ORIGINS")),
        offline=_flag(env.get("BOOKSTORE_OFFLINE")),
        user_agent=env.get("BOOKSTORE_USER_AGENT") or f"{SLUG}/{__version__}",
        providers=providers,
        google_books_api_key=env.get("GOOGLE_BOOKS_API_KEY") or None,
        auto_accept=float(env.get("BOOKSTORE_AUTO_ACCEPT", 0.88)),
        review_floor=float(env.get("BOOKSTORE_REVIEW_FLOOR", 0.45)),
        request_interval=float(env.get("BOOKSTORE_REQUEST_INTERVAL", 1.0)),
        http_timeout=float(env.get("BOOKSTORE_HTTP_TIMEOUT", 15.0)),
        cache_days=int(env.get("BOOKSTORE_CACHE_DAYS", 90)),
        currency=(env.get("BOOKSTORE_CURRENCY") or "USD").upper(),
        openlibrary_mirror=_path(env.get("BOOKSTORE_OPENLIBRARY_MIRROR")),
        card_images=_path(env.get("BOOKSTORE_CARD_IMAGES")),
        covers_dir=_path(env.get("BOOKSTORE_COVERS")),
        ocrmd_root=_path(env.get("BOOKSTORE_OCRMD_ROOT")),
        ollama_url=env.get("BOOKSTORE_OLLAMA_URL") or None,
        embed_model=env.get("BOOKSTORE_EMBED_MODEL") or "nomic-embed-text",
        chat_model=env.get("BOOKSTORE_CHAT_MODEL") or (ANTHROPIC_DEFAULT_MODEL if on_anthropic else "qwen3:8b"),
        neo4j_uri=env.get("BOOKSTORE_NEO4J_URI") or None,
        neo4j_user=env.get("BOOKSTORE_NEO4J_USER") or "neo4j",
        neo4j_password=env.get("BOOKSTORE_NEO4J_PASSWORD") or env.get("NEO4J_PASSWORD") or None,
        market_sources=market,
        market_max_age_days=int(env.get("BOOKSTORE_MARKET_MAX_AGE_DAYS", 30)),
        ebay_client_id=env.get("BOOKSTORE_EBAY_CLIENT_ID") or None,
        ebay_client_secret=env.get("BOOKSTORE_EBAY_CLIENT_SECRET") or None,
        ebay_marketplace=env.get("BOOKSTORE_EBAY_MARKETPLACE") or "EBAY_US",
        base_price_cents=_base_price(env.get("BOOKSTORE_BASE_PRICE")),
        pos_tax_basis_points=_rate(env.get("BOOKSTORE_POS_TAX_RATE")),
        till_hold_minutes=int(env.get("BOOKSTORE_TILL_HOLD_MINUTES", 240)),
        checkout_hold_minutes=int(env.get("BOOKSTORE_CHECKOUT_HOLD_MINUTES", 30)),
        shop_address=tuple(line.strip() for line in (env.get("BOOKSTORE_SHOP_ADDRESS") or "").split("|") if line.strip()),
        shop_phone=env.get("BOOKSTORE_SHOP_PHONE") or "",
        receipt_note=env.get("BOOKSTORE_RECEIPT_NOTE") or Settings.receipt_note,
        stripe_secret_key=env.get("BOOKSTORE_STRIPE_SECRET_KEY") or None,
        stripe_publishable_key=env.get("BOOKSTORE_STRIPE_PUBLISHABLE_KEY") or None,
        stripe_webhook_secret=env.get("BOOKSTORE_STRIPE_WEBHOOK_SECRET") or None,
        stripe_tax=_flag(env.get("BOOKSTORE_STRIPE_TAX")),
        ship_countries=_countries(env.get("BOOKSTORE_SHIP_COUNTRIES")),
        staff_mfa=_flag(env.get("BOOKSTORE_STAFF_MFA"), default=production),
        chat_provider=chat_provider,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
        ask_budget_cents=_dollars("BOOKSTORE_ASK_MONTHLY_BUDGET", env.get("BOOKSTORE_ASK_MONTHLY_BUDGET"), 1000),
        ask_price_in=_count("BOOKSTORE_ASK_PRICE_IN", env.get("BOOKSTORE_ASK_PRICE_IN"), ANTHROPIC_PRICE_IN if on_anthropic else 0),
        ask_price_out=_count("BOOKSTORE_ASK_PRICE_OUT", env.get("BOOKSTORE_ASK_PRICE_OUT"), ANTHROPIC_PRICE_OUT if on_anthropic else 0),
        ask_limit_hour=_count("BOOKSTORE_ASK_LIMIT_HOUR", env.get("BOOKSTORE_ASK_LIMIT_HOUR"), 5),
        ask_limit_day=_count("BOOKSTORE_ASK_LIMIT_DAY", env.get("BOOKSTORE_ASK_LIMIT_DAY"), 20),
        **_channel_settings(env, site_url),
    )
    if not 0 < settings.review_floor <= settings.auto_accept <= 1:
        raise ConfigError("need 0 < BOOKSTORE_REVIEW_FLOOR <= BOOKSTORE_AUTO_ACCEPT <= 1")
    return settings


def _channel_settings(env: Mapping[str, str], site_url: str) -> dict[str, object]:
    """The sales channels' settings (docs/sales-channels.md), checked so a typo fails at start-up rather than
    at the first sale."""
    paused = _list(env.get("BOOKSTORE_CHANNELS_PAUSED"))
    unknown = sorted(set(paused) - set(SALES_CHANNELS))
    if unknown:
        raise ConfigError(f"BOOKSTORE_CHANNELS_PAUSED names unknown channels: {', '.join(unknown)} (known: {', '.join(SALES_CHANNELS)})")
    version = (env.get("BOOKSTORE_SHOPIFY_API_VERSION") or SHOPIFY_API_VERSION).strip()
    if not re.fullmatch(r"\d{4}-(01|04|07|10)", version):
        raise ConfigError(f"BOOKSTORE_SHOPIFY_API_VERSION must be a quarterly version such as {SHOPIFY_API_VERSION}, not {version!r}")
    token = env.get("BOOKSTORE_EBAY_VERIFICATION_TOKEN") or None
    if token and not EBAY_TOKEN.fullmatch(token):
        raise ConfigError("BOOKSTORE_EBAY_VERIFICATION_TOKEN must be 32 to 80 letters, digits, underscores or hyphens (eBay's rule)")
    endpoint = (env.get("BOOKSTORE_EBAY_NOTIFICATION_ENDPOINT") or f"{site_url}/webhooks/ebay/account-deletion").strip()
    if token and not endpoint.startswith("https://"):
        raise ConfigError("BOOKSTORE_EBAY_NOTIFICATION_ENDPOINT must be an https address (eBay refuses others)")
    category = (env.get("BOOKSTORE_EBAY_CATEGORY_ID") or EBAY_BOOKS_CATEGORY).strip()
    if not category.isdigit():
        raise ConfigError(f"BOOKSTORE_EBAY_CATEGORY_ID must be an eBay category number, not {category!r}")
    return {
        "channels_paused": paused,
        "shopify_store_domain": _shopify_domain(env.get("BOOKSTORE_SHOPIFY_STORE_DOMAIN")),
        "shopify_admin_token": env.get("BOOKSTORE_SHOPIFY_ADMIN_TOKEN") or None,
        "shopify_client_id": env.get("BOOKSTORE_SHOPIFY_CLIENT_ID") or None,
        "shopify_client_secret": env.get("BOOKSTORE_SHOPIFY_CLIENT_SECRET") or None,
        "shopify_api_version": version,
        "shopify_webhook_secret": env.get("BOOKSTORE_SHOPIFY_WEBHOOK_SECRET") or env.get("BOOKSTORE_SHOPIFY_CLIENT_SECRET") or None,
        "shopify_location_id": _gid(env.get("BOOKSTORE_SHOPIFY_LOCATION_ID"), "Location", "BOOKSTORE_SHOPIFY_LOCATION_ID"),
        "shopify_publication_ids": tuple(_gid(p, "Publication", "BOOKSTORE_SHOPIFY_PUBLICATION_IDS")
                                         for p in _list(env.get("BOOKSTORE_SHOPIFY_PUBLICATION_IDS"))),
        "ebay_env": _choice(env, "BOOKSTORE_EBAY_ENV", ("sandbox", "production"), "production"),
        "ebay_refresh_token": env.get("BOOKSTORE_EBAY_REFRESH_TOKEN") or None,
        "ebay_fulfillment_policy_id": env.get("BOOKSTORE_EBAY_FULFILLMENT_POLICY_ID") or None,
        "ebay_payment_policy_id": env.get("BOOKSTORE_EBAY_PAYMENT_POLICY_ID") or None,
        "ebay_return_policy_id": env.get("BOOKSTORE_EBAY_RETURN_POLICY_ID") or None,
        "ebay_merchant_location_key": env.get("BOOKSTORE_EBAY_MERCHANT_LOCATION_KEY") or None,
        "ebay_category_id": category,
        "ebay_verification_token": token,
        "ebay_notification_endpoint": endpoint,
        "abebooks_username": env.get("BOOKSTORE_ABEBOOKS_USERNAME") or None,
        "abebooks_api_key": env.get("BOOKSTORE_ABEBOOKS_API_KEY") or None,
        "biblio_host": (env.get("BOOKSTORE_BIBLIO_HOST") or "ftp.biblio.com").strip(),
        "biblio_user": env.get("BOOKSTORE_BIBLIO_USER") or None,
        "biblio_password": env.get("BOOKSTORE_BIBLIO_PASSWORD") or None,
        "biblio_protocol": _choice(env, "BOOKSTORE_BIBLIO_PROTOCOL", ("ftps", "ftp", "sftp"), "ftps"),
        "biblio_format": _choice(env, "BOOKSTORE_BIBLIO_FORMAT", ("tsv", "uiee"), "tsv"),
    }


@lru_cache(maxsize=1)
def get() -> Settings:
    """The process's settings, read once. Django's settings module reads them through this. Under
    ``APP_ENV=test`` a checkout's ``.env`` is ignored: it configures a real shop."""
    return load_settings(dotenv=None if os.environ.get("APP_ENV") == "test" else Path(".env"))


def current() -> Settings:
    """The settings Django is running with (``settings.SHOP``): what a test overrides with ``override_settings``."""
    from django.conf import settings as django_settings

    return django_settings.SHOP
