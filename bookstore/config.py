"""Settings, read once from the environment (and an optional ``.env``) into a typed object.

Every variable is optional; see ``.env.example`` for the full list with defaults.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import SLUG, __version__

PROVIDERS = ("openlibrary", "googlebooks")
MARKET_SOURCES = ("betterworldbooks", "ebay")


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
    from .money import parse

    cents = parse(text)
    if cents is None or cents < 0:
        raise ValueError(f"BOOKSTORE_BASE_PRICE is not a price: {text!r}")
    return cents


def _flag(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    db_path: Path = Path("bookstore.db")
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
    cors_origins: tuple[str, ...] = field(default_factory=tuple)
    log_level: str = "INFO"
    log_format: str = "text"
    openlibrary_mirror: Path | None = None   # a file built by `bookstore mirror build`: answers Open Library questions locally
    card_images: Path | None = None          # the folder holding digitized cards' page images (pages/page-NNNN.png)
    covers_dir: Path | None = None           # local front covers ({cover id}-{size}.jpg), served at /covers/
    ollama_url: str | None = None            # a local Ollama for embeddings, search by meaning and questions
    embed_model: str = "nomic-embed-text"
    chat_model: str = "qwen3:8b"
    neo4j_uri: str | None = None             # the graph (bookstore graph ...), e.g. bolt://127.0.0.1:17687
    neo4j_user: str = "neo4j"
    neo4j_password: str | None = None
    ocrmd_root: Path | None = None           # ocrmd's root folder: `bookstore text import --doc SLUG` finds its exports there
    market_sources: tuple[str, ...] = ("betterworldbooks",)   # where `bookstore market collect` asks for prices
    market_max_age_days: int = 30            # a price younger than this is not asked for again
    ebay_client_id: str | None = None        # eBay's Browse API (an application key pair from developer.ebay.com)
    ebay_client_secret: str | None = None
    ebay_marketplace: str = "EBAY_US"
    base_price_cents: int = 1984             # the shop's base price, added to every book's estimated value for its total

    def with_db(self, path: str | Path | None) -> "Settings":
        return self if path is None else replace(self, db_path=Path(path))


def load_settings(env: dict[str, str] | None = None, dotenv: Path | None = Path(".env")) -> Settings:
    """Build Settings from ``env`` (default: ``os.environ`` over ``.env``)."""
    if env is None:
        merged = _read_dotenv(dotenv) if dotenv else {}
        merged.update(os.environ)
        env = merged
    providers = tuple(p.strip() for p in env.get("BOOKSTORE_PROVIDERS", ",".join(PROVIDERS)).split(",") if p.strip())
    unknown = sorted(set(providers) - set(PROVIDERS))
    if unknown:
        raise ValueError(f"BOOKSTORE_PROVIDERS names unknown providers: {', '.join(unknown)} (known: {', '.join(PROVIDERS)})")
    origins = tuple(o.strip() for o in env.get("BOOKSTORE_CORS_ORIGINS", "").split(",") if o.strip())
    market = tuple(s.strip() for s in env.get("BOOKSTORE_MARKET_SOURCES", "betterworldbooks").split(",") if s.strip())
    unknown = sorted(set(market) - set(MARKET_SOURCES))
    if unknown:
        raise ValueError(f"BOOKSTORE_MARKET_SOURCES names unknown sources: {', '.join(unknown)} (known: {', '.join(MARKET_SOURCES)})")
    settings = Settings(
        db_path=Path(env.get("BOOKSTORE_DB", "bookstore.db")),
        offline=_flag(env.get("BOOKSTORE_OFFLINE")),
        user_agent=env.get("BOOKSTORE_USER_AGENT") or f"bookstore/{__version__}",
        providers=providers,
        google_books_api_key=env.get("GOOGLE_BOOKS_API_KEY") or None,
        auto_accept=float(env.get("BOOKSTORE_AUTO_ACCEPT", 0.88)),
        review_floor=float(env.get("BOOKSTORE_REVIEW_FLOOR", 0.45)),
        request_interval=float(env.get("BOOKSTORE_REQUEST_INTERVAL", 1.0)),
        http_timeout=float(env.get("BOOKSTORE_HTTP_TIMEOUT", 15.0)),
        cache_days=int(env.get("BOOKSTORE_CACHE_DAYS", 90)),
        currency=env.get("BOOKSTORE_CURRENCY", "USD").upper(),
        cors_origins=origins,
        log_level=env.get("LOG_LEVEL", "INFO").upper(),
        log_format=env.get("LOG_FORMAT", "text").lower(),
        openlibrary_mirror=Path(env["BOOKSTORE_OPENLIBRARY_MIRROR"]) if env.get("BOOKSTORE_OPENLIBRARY_MIRROR") else None,
        card_images=Path(env["BOOKSTORE_CARD_IMAGES"]) if env.get("BOOKSTORE_CARD_IMAGES") else None,
        covers_dir=Path(env["BOOKSTORE_COVERS"]) if env.get("BOOKSTORE_COVERS") else None,
        ollama_url=env.get("BOOKSTORE_OLLAMA_URL") or None,
        embed_model=env.get("BOOKSTORE_EMBED_MODEL") or "nomic-embed-text",
        chat_model=env.get("BOOKSTORE_CHAT_MODEL") or "qwen3:8b",
        neo4j_uri=env.get("BOOKSTORE_NEO4J_URI") or None,
        neo4j_user=env.get("BOOKSTORE_NEO4J_USER") or "neo4j",
        neo4j_password=env.get("BOOKSTORE_NEO4J_PASSWORD") or env.get("NEO4J_PASSWORD") or None,
        ocrmd_root=Path(env["BOOKSTORE_OCRMD_ROOT"]).expanduser() if env.get("BOOKSTORE_OCRMD_ROOT") else None,
        market_sources=market,
        market_max_age_days=int(env.get("BOOKSTORE_MARKET_MAX_AGE_DAYS", 30)),
        ebay_client_id=env.get("BOOKSTORE_EBAY_CLIENT_ID") or None,
        ebay_client_secret=env.get("BOOKSTORE_EBAY_CLIENT_SECRET") or None,
        ebay_marketplace=env.get("BOOKSTORE_EBAY_MARKETPLACE") or "EBAY_US",
        base_price_cents=_base_price(env.get("BOOKSTORE_BASE_PRICE")),
    )
    if not 0 < settings.review_floor <= settings.auto_accept <= 1:
        raise ValueError("need 0 < BOOKSTORE_REVIEW_FLOOR <= BOOKSTORE_AUTO_ACCEPT <= 1")
    return settings
