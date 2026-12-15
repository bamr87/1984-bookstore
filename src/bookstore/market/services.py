"""The open market: what copies of the shop's books are offered for elsewhere, and an estimated retail
value for each book drawn from it.

A price is a fact about an ISBN (or, for a book with none, about a title search), not about one of the
shop's books, so prices are kept by ISBN and source, as history: every collection appends. Beside them,
``market_isbns`` records which ISBNs price which book, and how close each is to the shop's copy:

- ``confirmed``: the book's own ISBN, confirmed by a person;
- ``probable``: the edition the evidence points to (its card, its copyright page), not yet confirmed;
- ``edition``: another of the editions ranked against the card;
- ``work``: another edition of the same work, from the local Open Library mirror, for a book whose
  ranked editions carry no ISBN.

Sources (``BOOKSTORE_MARKET_SOURCES``):

- ``betterworldbooks``: Better World Books' used and new prices, its copy counts and its "market
  price", through Open Library's price lookup (``openlibrary.org/prices.json``). No key; undocumented,
  so it may change.
- ``ebay``: fixed-price listings in eBay's Books category, through the Browse API, by ISBN, or by title
  and author for a book with no ISBN. Needs an application key pair. Asking prices, not sales.

A book's value comes from the used prices of the closest group of ISBNs that has any: the median of its
edition's, then the lowest of other editions of the work (each is a substitute, and a reader buys the
cheapest, so one scarce edition's asking price cannot set it), then the median of a title search. A
"market price" never sets a value: where a copy is on offer it runs close to the used price, and where
none is it can be a seller's software asking hundreds of dollars for a common out-of-print paperback.
A book with no used price gets the median value of the priced books with the same binding, marked low
confidence, and its explanation names any market price it left out. Every value is an estimate for a
used copy in ordinary condition.
"""

from __future__ import annotations

import base64
import logging
import re
import statistics
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote_plus

import httpx
from django.db import connection, transaction
from django.db.models import Count, Max, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rapidfuzz import fuzz

from ..catalog.models import Book, BookEdition
from ..catalog.services import authors_of
from ..conf import Settings
from ..core import money
from ..core.audit import iso, log_event
from ..core.errors import DomainError
from ..core.text import fold
from .models import BookValue, MarketIsbn, MarketQuote

log = logging.getLogger("bookstore.market")

OPEN_LIBRARY_PRICES = "https://openlibrary.org/prices.json"
EBAY_TOKEN = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
EBAY_BOOKS = "267"               # Books & Magazines
EBAY_NEW = {"1000", "1500"}      # New, New other; every other condition is a used copy
EBAY_INTERVAL = 0.25
SOURCE_NAMES = {"betterworldbooks": "Better World Books", "ebay": "eBay"}
TIER_OF = {"confirmed": "edition", "probable": "edition", "edition": "work", "work": "work", "title": "title"}
TIERS = ("edition", "work", "title")   # where a value may come from, closest first: used prices only
SIMILAR_MIN = 20                 # priced books a binding needs before its median stands in for an unpriced book
MIRROR_ISBNS = 2                 # other editions of the work to price, for a book whose ranked editions have none
DEEPER_ISBNS = 8                 # with --deeper: more of them, for a book no used copy was found for yet
TITLE_LIKENESS = 85              # how closely an eBay listing's title must match a book's, for a title search
HISTORY_LIMIT = 200
PLURAL = {"paperback": "paperbacks", "hardcover": "hardcovers"}
# A quote's columns without the source's raw answer (a few KB each): what valuing and showing read.
QUOTE_FIELDS = ("id", "source", "isbn13", "book_id", "query", "found", "used_cents", "used_offers", "new_cents", "new_offers",
                "market_cents", "low_cents", "median_cents", "high_cents", "listings", "currency", "url", "fetched_at")


class MarketError(DomainError):
    """A market rule was broken (asked about a book the catalog does not have)."""


@dataclass
class Quote:
    """What one source said about one ISBN (or one book's title) at one time."""

    source: str
    isbn13: str | None = None
    book_id: int | None = None
    query: str | None = None
    found: bool = False
    used_cents: int | None = None
    used_offers: int | None = None
    new_cents: int | None = None
    new_offers: int | None = None
    market_cents: int | None = None
    low_cents: int | None = None
    median_cents: int | None = None
    high_cents: int | None = None
    listings: int | None = None
    currency: str = "USD"
    url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Point:
    """One price a value can rest on."""

    kind: str                    # used | market | new
    cents: int
    offers: int | None
    source: str
    isbn13: str | None
    relation: str                # confirmed | probable | edition | work | title
    fetched_at: str | None       # ISO-8601 UTC: a point is kept in a value's JSON detail


# ---------------------------------------------------------------- reading the sources' answers

def _cents(value: Any) -> int | None:
    """A price as cents: nothing for a missing, unreadable or zero price."""
    match = re.search(r"\d[\d,]*(?:\.\d{1,2})?", str(value or ""))
    if not match:
        return None
    try:
        return money.parse(match.group(0).replace(",", "")) or None
    except ValueError:
        return None


def _count(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _median(values: list[int]) -> int | None:
    return round(statistics.median(values)) if values else None


def _unwrap(url: str | None) -> str | None:
    """Open Library's link to Better World Books goes through an affiliate redirect: link to the shop itself."""
    match = re.search(r"https?://(?:www\.)?betterworldbooks\.com/\S*$", url or "")
    return "https://www." + match.group(0).split("://", 1)[1].removeprefix("www.") if match else None


def _storable(value: Any) -> Any:
    """A source's answer as Postgres can keep it: a NUL character cannot be stored in JSON text, so it goes."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {str(k).replace("\x00", ""): _storable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_storable(v) for v in value]
    return value


def parse_betterworldbooks(isbn13: str, payload: dict[str, Any]) -> Quote:
    """Open Library's ``/prices.json`` answer: Better World Books' offer for one ISBN."""
    bwb = (payload or {}).get("betterworldbooks") or {}
    used_offers, new_offers = _count(bwb.get("used_qty")), _count(bwb.get("new_qty"))
    used = _cents(bwb.get("used_price")) if used_offers else None
    new = _cents(bwb.get("new_price")) if new_offers else None
    market = _cents(bwb.get("market_price"))
    return Quote("betterworldbooks", isbn13=isbn13, found=bool(used or new or market),
                 used_cents=used, used_offers=used_offers if used else 0, new_cents=new, new_offers=new_offers if new else 0,
                 market_cents=market, url=_unwrap(bwb.get("url")), raw=payload or {})


def parse_ebay(payload: dict[str, Any], *, isbn13: str | None = None, book_id: int | None = None, query: str | None = None,
               keep: Callable[[dict[str, Any]], bool] | None = None) -> Quote:
    """A Browse API search: the fixed-price listings, split into new and used copies."""
    used: list[int] = []
    new: list[int] = []
    currency: str | None = None
    kept = []
    for item in (payload or {}).get("itemSummaries") or []:
        if keep is not None and not keep(item):
            continue
        price = item.get("price") or {}
        cents = _cents(price.get("value"))
        if not cents:
            continue
        currency = currency or price.get("currency")
        (new if str(item.get("conditionId")) in EBAY_NEW else used).append(cents)
        kept.append({k: item.get(k) for k in ("itemId", "title", "price", "condition", "conditionId", "itemWebUrl")})
    every = sorted(used + new)
    return Quote(
        "ebay", isbn13=isbn13, book_id=book_id, query=query, found=bool(every),
        used_cents=_median(used), used_offers=len(used), new_cents=_median(new), new_offers=len(new),
        low_cents=every[0] if every else None, median_cents=_median(every), high_cents=every[-1] if every else None,
        listings=len(every), currency=(currency or "USD").upper()[:3],
        url=f"https://www.ebay.com/sch/i.html?_nkw={quote_plus(isbn13 or query or '')}",
        raw={"total": (payload or {}).get("total"), "items": kept},
    )


# ---------------------------------------------------------------- asking the sources

def _surname(author: str | None) -> str:
    """"Tolkien, J.R.R." and "J.R.R. Tolkien" both give "tolkien"."""
    author = (author or "").strip()
    if not author:
        return ""
    return fold(author.split(",")[0] if "," in author else author.split()[-1])


class Market:
    """The door to the market sources: it spaces requests out per source and turns a failure into a
    logged miss, so one bad answer never stops a collection. A source that refuses (401, 403, 429) is
    left alone for the rest of the run."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self._own_client = client is None
        self.client = client or httpx.Client(timeout=settings.http_timeout, headers={"User-Agent": settings.user_agent}, follow_redirects=True)
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._token: tuple[str, float] | None = None
        self.requests = 0
        self.errors: list[str] = []
        self.disabled: set[str] = set()

    @property
    def sources(self) -> list[str]:
        """The sources this run will ask: none when offline, and eBay only with its key pair."""
        if self.settings.offline:
            return []
        return [s for s in self.settings.market_sources if s not in self.disabled and (s != "ebay" or self._ebay_keys())]

    def unavailable(self) -> list[str]:
        """Why a configured source will not be asked."""
        reasons = []
        if self.settings.offline:
            reasons.append("offline: no source is asked")
        elif "ebay" in self.settings.market_sources and not self._ebay_keys():
            reasons.append("ebay: set BOOKSTORE_EBAY_CLIENT_ID and BOOKSTORE_EBAY_CLIENT_SECRET (an application key pair from developer.ebay.com)")
        return reasons

    def _ebay_keys(self) -> bool:
        return bool(self.settings.ebay_client_id and self.settings.ebay_client_secret)

    def _request(self, source: str, method: str, url: str, **kwargs: Any) -> Any | None:
        interval = self.settings.request_interval if source == "betterworldbooks" else EBAY_INTERVAL
        with self._lock:
            wait = interval - (time.monotonic() - self._last.get(source, 0.0))
            if wait > 0:
                time.sleep(wait)
            self._last[source] = time.monotonic()
        try:
            self.requests += 1
            response = self.client.request(method, url, **kwargs)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            message = f"{source}: HTTP {status}" if status else f"{source}: {type(exc).__name__}: {exc}"
            if status in (401, 403, 429):
                self.disabled.add(source)
                message += f" — {source} is skipped for the rest of this run"
            self.errors.append(message[:300])
            log.warning("market lookup failed: %s", message, extra={"source": source, "status": status})
            return None

    def betterworldbooks(self, isbn13: str) -> Quote | None:
        payload = self._request("betterworldbooks", "GET", OPEN_LIBRARY_PRICES, params={"isbn": isbn13})
        return None if payload is None else parse_betterworldbooks(isbn13, payload)

    def _ebay_token(self) -> str | None:
        if self._token and self._token[1] > time.monotonic() + 60:
            return self._token[0]
        pair = f"{self.settings.ebay_client_id}:{self.settings.ebay_client_secret}".encode()
        payload = self._request("ebay", "POST", EBAY_TOKEN, data={"grant_type": "client_credentials", "scope": EBAY_SCOPE},
                                headers={"Authorization": "Basic " + base64.b64encode(pair).decode()})
        if not isinstance(payload, dict) or not payload.get("access_token"):
            self.disabled.add("ebay")
            return None
        self._token = (payload["access_token"], time.monotonic() + float(payload.get("expires_in") or 7200))
        return self._token[0]

    def _ebay(self, q: str) -> Any | None:
        token = self._ebay_token()
        if token is None:
            return None
        return self._request("ebay", "GET", EBAY_SEARCH, params={
            "q": q, "category_ids": EBAY_BOOKS, "limit": 50,
            "filter": f"buyingOptions:{{FIXED_PRICE}},priceCurrency:{self.settings.currency}",
        }, headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": self.settings.ebay_marketplace})

    def ebay_isbn(self, isbn13: str) -> Quote | None:
        payload = self._ebay(isbn13)
        return None if payload is None else parse_ebay(payload, isbn13=isbn13)

    def ebay_title(self, book_id: int, title: str, author: str | None) -> Quote | None:
        """For a book with no ISBN: listings whose title matches its title (and its author's surname)."""
        surname = _surname(author)
        query = " ".join(x for x in (title, surname) if x)[:100]
        want = fold(title)

        def keep(item: dict[str, Any]) -> bool:
            listed = fold(item.get("title") or "")
            return fuzz.token_set_ratio(want, listed) >= TITLE_LIKENESS and (not surname or surname in listed)

        payload = self._ebay(query)
        return None if payload is None else parse_ebay(payload, book_id=book_id, query=query, keep=keep)

    def ask(self, source: str, isbn13: str | None = None, book: dict[str, Any] | None = None) -> Quote | None:
        if source == "betterworldbooks":
            return self.betterworldbooks(isbn13) if isbn13 else None
        if source == "ebay":
            if isbn13:
                return self.ebay_isbn(isbn13)
            if book:
                return self.ebay_title(book["id"], book["title"], book.get("author"))
        return None

    def close(self) -> None:
        if self._own_client:
            self.client.close()


def open_market(settings: Settings) -> Market:
    """The market sources for one request or one command run (a test swaps this for one on its fake web)."""
    return Market(settings)


@lru_cache(maxsize=4)
def _mirror_at(path: Path) -> Any:
    from ..enrich.mirror import Mirror

    return Mirror(path)


def open_mirror(settings: Settings) -> Any | None:
    """The local Open Library mirror (``BOOKSTORE_OPENLIBRARY_MIRROR``), opened once per file and shared,
    since it only reads; None when there is none."""
    return _mirror_at(Path(settings.openlibrary_mirror)) if settings.openlibrary_mirror else None


# ---------------------------------------------------------------- which ISBNs price a book

def _work_isbns(mirror: Any, work_keys: list[str], *, by: int | None = None, n: int = MIRROR_ISBNS,
                skip: Iterable[str] = ()) -> list[str]:
    """Editions of the work (and of its other records) that carry an ISBN, closest to the shop's copy
    first: English; for a carded book, those printed by the card's date, the latest of them first (the
    printing in print when the shop bought it), then later reprints, the earliest first, as stand-ins."""
    skipped = set(skip)
    found: dict[str, Any] = {}
    for key in work_keys:
        for e in mirror.editions(key):
            if e.isbn13 and e.isbn13 not in skipped:
                found.setdefault(e.isbn13, e)

    def closeness(e: Any) -> tuple:
        later = bool(by and e.year and e.year > by)
        return (e.language not in (None, "eng"), later, (e.year or 9999) if later else -(e.year or 0))

    return [e.isbn13 for e in sorted(found.values(), key=closeness)[:n]]


def _published_by(book_id: int) -> int | None:
    from ..enrich.editions import CardEvidence, cards_for_book

    return CardEvidence.from_cards(cards_for_book(book_id)).published_by


def _relations(book_ids: Iterable[int] | None = None) -> dict[int, dict[str, str]]:
    """Each book's ISBNs, closest first, with how each relates to it, from the catalog alone: its own,
    its ranked editions', and the other editions of its work recorded earlier. ``None``: every book."""
    books = Book.objects.all()
    editions = BookEdition.objects.filter(isbn13__isnull=False).exclude(isbn13="")
    works = MarketIsbn.objects.filter(relation="work")
    if book_ids is not None:
        ids = list(book_ids)
        books, editions, works = books.filter(id__in=ids), editions.filter(book_id__in=ids), works.filter(book_id__in=ids)
    out: dict[int, dict[str, str]] = {}
    for book_id, isbn13 in books.order_by("id").values_list("id", "isbn13"):
        out[book_id] = {isbn13: "confirmed"} if isbn13 else {}
    for book_id, isbn13, probable, confirmed in editions.order_by("book_id", "-confirmed", "-probable", "rank").values_list(
            "book_id", "isbn13", "probable", "confirmed"):
        if book_id in out:
            out[book_id].setdefault(isbn13, "confirmed" if confirmed else "probable" if probable else "edition")
    for book_id, isbn13 in works.order_by("id").values_list("book_id", "isbn13"):
        if book_id in out:
            out[book_id].setdefault(isbn13, "work")
    return out


def _isbns(relations: dict[int, dict[str, str]], mirror: Any = None, *, deeper: bool = False) -> dict[int, list[tuple[str, str]]]:
    """``relations`` with, from the mirror, other editions of the work for a book whose ranked editions
    carry no ISBN (and, with ``deeper``, more of them for a book the market has not priced yet)."""
    if mirror is not None and relations:
        ids = list(relations)
        work_keys = dict(Book.objects.filter(id__in=ids).exclude(work_key__isnull=True).exclude(work_key="")
                         .values_list("id", "work_key"))
        priced = (set(BookValue.objects.filter(book_id__in=ids).exclude(basis="similar").values_list("book_id", flat=True))
                  if deeper else set())
        for book_id, found in relations.items():
            key = work_keys.get(book_id)
            if not key:
                continue
            unpriced = deeper and book_id not in priced
            if unpriced or not found:
                siblings: list[str] = []
                if unpriced:
                    from ..enrich.editions import sibling_works

                    siblings = sibling_works(mirror, key)
                for isbn13 in _work_isbns(mirror, [key, *siblings], by=_published_by(book_id),
                                          n=DEEPER_ISBNS if unpriced else MIRROR_ISBNS, skip=found):
                    found.setdefault(isbn13, "work")
    return {book_id: list(found.items()) for book_id, found in relations.items()}


def isbns_for(book_id: int, mirror: Any = None, *, deeper: bool = False) -> list[tuple[str, str]]:
    """The ISBNs that can price a book, closest first, with how each relates to it. With ``deeper``, a
    book the market has not priced yet also gets more editions of its work, from all its records."""
    return _isbns(_relations([book_id]), mirror, deeper=deeper).get(book_id, [])


# ---------------------------------------------------------------- collecting

def store(quote: Quote, *, at: datetime | None = None) -> int:
    """Keep one answer, as history."""
    row = MarketQuote.objects.create(
        source=quote.source, isbn13=quote.isbn13, book_id=quote.book_id, query=quote.query, found=bool(quote.found),
        used_cents=quote.used_cents, used_offers=quote.used_offers, new_cents=quote.new_cents, new_offers=quote.new_offers,
        market_cents=quote.market_cents, low_cents=quote.low_cents, median_cents=quote.median_cents, high_cents=quote.high_cents,
        listings=quote.listings, currency=quote.currency, url=quote.url, raw=_storable(quote.raw or {}),
        fetched_at=at or timezone.now(),
    )
    return row.id


def collect(market: Market, *, book_ids: Iterable[int] | None = None, mirror: Any = None, refresh: bool = False,
            deeper: bool = False, limit: int | None = None, progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Ask each market source about every book's ISBNs (and eBay, by title, about a book with none),
    skipping what was asked within ``market_max_age_days`` unless ``refresh``; then value every book again.
    ``deeper`` (with the mirror) also asks about up to ``DEEPER_ISBNS`` more editions of each book the
    market has not priced yet; they are kept, and asked again on later runs.

    No transaction is open while a source is being asked: each answer is saved as it comes in, so a run
    can be stopped and started again."""
    one_book = book_ids is not None
    plan = _plan(market, book_ids, mirror, refresh, deeper)
    jobs, waiting = plan["jobs"], 0
    if limit is not None:
        waiting, jobs = max(0, len(jobs) - limit), jobs[:limit]
    asked = found = 0
    for n, (source, isbn13, book) in enumerate(jobs, 1):
        if source not in market.disabled:
            quote = market.ask(source, isbn13, book)
            if quote is not None:
                store(quote)
                asked += 1
                found += int(quote.found)
        if progress:
            progress(n, len(jobs))
    ids = plan["ids"]
    with transaction.atomic():
        valued = value_books(currency=market.settings.currency, base_cents=market.settings.base_price_cents)
        log_event("market.collected", book_id=ids[0] if one_book and len(ids) == 1 else None,
                  sources=plan["sources"], asked=asked, found=found, valued=valued["valued"])
    return {"books": len(ids), "isbns": plan["isbns"], "sources": plan["sources"], "asked": asked, "found": found,
            "fresh": plan["fresh"], "waiting": waiting, "requests": market.requests, "errors": market.errors[-10:],
            "unavailable": market.unavailable(), **valued}


def _plan(market: Market, book_ids: Iterable[int] | None, mirror: Any, refresh: bool, deeper: bool = False) -> dict[str, Any]:
    """Record which ISBNs price which book, and list what to ask: (source, ISBN, or the book for a title search)."""
    if book_ids is not None:
        ids = list(dict.fromkeys(int(b) for b in book_ids))
        known = set(Book.objects.filter(id__in=ids).values_list("id", flat=True))
        missing = [b for b in ids if b not in known]
        if missing:
            raise MarketError(f"no book {missing[0]}")
        relations = _relations(ids)
    else:
        relations = _relations()
        ids = list(relations)
    pairs = _isbns(relations, mirror, deeper=deeper)
    with transaction.atomic():
        stale = MarketIsbn.objects.exclude(relation="work")
        (stale if book_ids is None else stale.filter(book_id__in=ids)).delete()
        MarketIsbn.objects.bulk_create(
            [MarketIsbn(book_id=book_id, isbn13=isbn13, relation=relation) for book_id in ids for isbn13, relation in pairs[book_id]],
            update_conflicts=True, unique_fields=["book", "isbn13"], update_fields=["relation"], batch_size=2000)
    every_isbn = {i for p in pairs.values() for i, _ in p}
    fresh_isbns: set[tuple[str, str]] = set()
    fresh_books: set[tuple[str, int]] = set()
    if not refresh:
        recent = MarketQuote.objects.filter(fetched_at__gte=timezone.now() - timedelta(days=market.settings.market_max_age_days))
        if every_isbn:
            fresh_isbns = set(recent.filter(isbn13__in=every_isbn).values_list("source", "isbn13").distinct())
        fresh_books = set(recent.filter(isbn13__isnull=True, book_id__in=ids).values_list("source", "book_id").distinct())
    sources = market.sources
    titles = dict(Book.objects.filter(id__in=[b for b in ids if not pairs[b]]).values_list("id", "title")) if "ebay" in sources else {}
    jobs: list[tuple[str, str | None, dict[str, Any] | None]] = []
    seen: set[tuple[str, str]] = set()
    fresh = 0
    for source in sources:
        for book_id in ids:
            if pairs[book_id]:
                for isbn13, _ in pairs[book_id]:
                    if (source, isbn13) in seen:
                        continue
                    seen.add((source, isbn13))
                    if (source, isbn13) in fresh_isbns:
                        fresh += 1
                    else:
                        jobs.append((source, isbn13, None))
            elif source == "ebay":
                if (source, book_id) in fresh_books:
                    fresh += 1
                else:
                    jobs.append((source, None, {"id": book_id, "title": titles[book_id], "author": (authors_of(book_id) or [None])[0]}))
    return {"ids": ids, "isbns": len(every_isbn), "sources": sources, "jobs": jobs, "fresh": fresh}


# ---------------------------------------------------------------- valuing

def _latest(isbns: Iterable[str] | None, book_ids: Iterable[int] | None) -> list[dict[str, Any]]:
    """The latest quote from each source for each ISBN, and for each book's own title searches (``None``:
    every ISBN, every book)."""
    by_isbn = MarketQuote.objects.filter(isbn13__isnull=False)
    if isbns is not None:
        wanted = list(isbns)
        by_isbn = by_isbn.filter(isbn13__in=wanted) if wanted else MarketQuote.objects.none()
    by_title = MarketQuote.objects.filter(isbn13__isnull=True)
    if book_ids is not None:
        books = list(book_ids)
        by_title = by_title.filter(book_id__in=books) if books else MarketQuote.objects.none()
    return [*by_isbn.order_by("isbn13", "source", "-id").distinct("isbn13", "source").values(*QUOTE_FIELDS),
            *by_title.order_by("book_id", "source", "-id").distinct("book_id", "source").values(*QUOTE_FIELDS)]


def _grouped(rows: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]]:
    """Latest quotes by ISBN, and the title searches' by book."""
    by_isbn: dict[str, list[dict[str, Any]]] = {}
    by_book: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        if row["isbn13"]:
            by_isbn.setdefault(row["isbn13"], []).append(row)
        else:
            by_book.setdefault(row["book_id"], []).append(row)
    return by_isbn, by_book


def _points(row: dict[str, Any], relation: str, currency: str) -> list[Point]:
    if not row["found"] or (row["currency"] or "USD").upper() != currency.upper():
        return []
    common = {"source": row["source"], "isbn13": row["isbn13"], "relation": relation, "fetched_at": iso(row["fetched_at"])}
    points = []
    if row["used_cents"]:
        points.append(Point("used", row["used_cents"], row["used_offers"], **common))
    if row["market_cents"]:
        points.append(Point("market", row["market_cents"], None, **common))
    if row["new_cents"]:
        points.append(Point("new", row["new_cents"], row["new_offers"], **common))
    return points


def _copies(n: int | None) -> str:
    return "" if not n else f" ({n} cop{'y' if n == 1 else 'ies'})"


def _explain(tier: str, chosen: list[Point], currency: str) -> str:
    def price(p: Point) -> str:
        name = SOURCE_NAMES.get(p.source, p.source)
        if p.source == "ebay":
            return f"eBay {money.fmt(p.cents, currency)} (median of {p.offers} listing{'s' if p.offers != 1 else ''})"
        return f"{name} {money.fmt(p.cents, currency)}{_copies(p.offers)}"

    lowest = " The value is the lowest of these." if tier == "work" and len(chosen) > 1 else ""
    prices = "; ".join(price(p) + (f", ISBN {p.isbn13}" if tier == "work" else "") for p in chosen)
    if tier == "edition":
        p = chosen[0]
        which = "its edition" if p.relation == "confirmed" else "the probable edition (not confirmed)"
        return f"Used copies of {which}, ISBN {p.isbn13}: {prices}."
    if tier == "work":
        return f"No used copy of its own edition on offer; used copies of other editions of the work: {prices}.{lowest}"
    return f"No ISBN to look up; eBay listings found by its title and author: {prices}."


def _points_for(book_id: int, relation_of: dict[str, str], by_isbn: dict[str, list[dict[str, Any]]],
                by_book: dict[int, list[dict[str, Any]]], currency: str) -> list[Point]:
    """Every latest price that bears on a book, tagged with how close its ISBN is to the shop's copy."""
    points: list[Point] = []
    for isbn13, relation in relation_of.items():
        for row in by_isbn.get(isbn13, []):
            points += _points(row, relation, currency)
    for row in by_book.get(book_id, []):
        points += _points(row, "title", currency)
    return points


def appraise(book_id: int, *, currency: str = "USD") -> dict[str, Any] | None:
    """A book's value from the market's used prices, or None when no used copy is on offer for it."""
    relation_of = dict(isbns_for(book_id))
    by_isbn, by_book = _grouped(_latest(list(relation_of), [book_id]))
    return _appraise(_points_for(book_id, relation_of, by_isbn, by_book, currency), currency)


def _appraise(points: list[Point], currency: str) -> dict[str, Any] | None:
    for tier in TIERS:
        chosen = sorted((p for p in points if TIER_OF[p.relation] == tier and p.kind == "used"), key=lambda p: p.cents)
        if chosen:
            break
    else:
        return None
    cents = [p.cents for p in chosen]
    offers = sum(p.offers or 0 for p in chosen)
    broad = len(chosen) >= 2 or offers >= 3
    confidence = {"edition": "high" if broad else "medium", "work": "medium" if broad else "low",
                  "title": "medium" if offers >= 5 else "low"}[tier]
    # another edition is a substitute: a reader buys the cheapest, so one scarce edition's asking price cannot set the value
    value = cents[0] if tier == "work" else _median(cents)
    return {"value_cents": value, "low_cents": cents[0], "high_cents": cents[-1], "basis": tier,
            "confidence": confidence, "points": len(chosen), "offers": offers, "explanation": _explain(tier, chosen, currency),
            "detail": {"used": [asdict(p) for p in chosen], "other": [asdict(p) for p in points if p not in chosen]}}


def _set_aside(aside: list[Point], currency: str) -> str:
    if not aside:
        return ""
    prices = " and ".join(f"{SOURCE_NAMES.get(p.source, p.source)} {money.fmt(p.cents, currency)}" for p in aside)
    return (f" The market price given for its edition ({prices}) is left out: with no copy on offer it is an asking price"
            " for a scarce book, which can be far from what a copy fetches.")


# The traits a book without a used price is compared on, from most to least telling: its binding, the
# list price on its inventory card (in 1978-84 dollars) and whether a university, college or museum
# published it. Among the shop's 1,540 market-priced books all three go with higher used prices, if
# loosely (a $15-30 card, a university press: medians near $9.50 against $6.50).
LIST_BANDS = ((0, 299), (300, 499), (500, 799), (800, 1499), (1500, 2999), (3000, None))
ACADEMIC = re.compile(r"\b(univ|university|college|institut|museum|smithsonian|academ)", re.I)


def first_cards(book_ids: Iterable[int] | None = None) -> dict[int, dict[str, Any]]:
    """Each book's first inventory card's list price (cents, as read from it) and publisher. ``None``: every book."""
    from ..intake.models import Scan

    scans = Scan.objects.filter(source="card", book__isnull=False)
    if book_ids is not None:
        scans = scans.filter(book_id__in=list(book_ids))
    rows = scans.order_by("book_id", "id").distinct("book_id").values("book_id", "raw__card__list_price_cents", "raw__card__publisher")
    return {r["book_id"]: {"list_price_cents": r["raw__card__list_price_cents"], "publisher": r["raw__card__publisher"]} for r in rows}


def whole_cents(value: Any) -> int | None:
    """A card's list price only when it was read as a whole number of cents."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _traits() -> dict[int, tuple[str | None, int | None, bool]]:
    cards = first_cards()
    out = {}
    for book_id, binding, publisher in Book.objects.order_by("id").values_list("id", "binding", "publisher"):
        card = cards.get(book_id, {})
        price = whole_cents(card.get("list_price_cents"))
        band = next((i for i, (low, high) in enumerate(LIST_BANDS) if price is not None and price >= low and (high is None or price <= high)), None)
        card_publisher = card.get("publisher") if isinstance(card.get("publisher"), str) else None
        academic = bool(ACADEMIC.search(" ".join(p for p in (publisher, card_publisher) if p)))
        out[book_id] = (binding, band, academic)
    return out


ANY = "*"   # any binding: a book with none recorded is compared across bindings


def _comparable_keys(binding: str | None, band: int | None, academic: bool) -> list[tuple]:
    """The groups a book is compared within, narrowest first, ending with every priced book."""
    b = binding or ANY
    keys = [(b, band, academic), (b, band, None)] if band is not None else []
    if b != ANY:
        keys.append((b, None, None))
    return keys + [(ANY, None, None)]


def _comparable_label(binding: str | None, band: int | None, academic: bool | None, currency: str) -> str:
    kind = PLURAL.get(binding or "", "books") if binding and binding != ANY else "books"
    if academic:
        kind = f"{kind} from university, college or museum presses"
    if band is not None:
        low, high = LIST_BANDS[band]

        def whole(cents: int) -> str:
            return money.fmt(cents, currency).removesuffix(".00")

        price = f"{whole(low)}–{whole(high + 1)}" if high is not None else f"{whole(low)} or more"
        kind += f" listed at {price} on their cards"
    return kind


def value_books(*, currency: str = "USD", base_cents: int = 0) -> dict[str, Any]:
    """Value every book again: from its prices where it has any, else from the priced books most like it. Each
    value carries the shop's base price beside it (``base_cents``); ``total_cents`` is the two added up."""
    traits = _traits()
    relations = _relations()
    by_isbn, by_book = _grouped(_latest(None, None))
    points = {book_id: _points_for(book_id, relations.get(book_id, {}), by_isbn, by_book, currency) for book_id in traits}
    appraised = {book_id: _appraise(points[book_id], currency) for book_id in traits}
    # every priced book's value under each group it belongs to, once: its binding's groups and the any-binding ones
    groups: dict[tuple, list[int]] = {}
    for book_id, value in appraised.items():
        if value:
            binding, band, academic = traits[book_id]
            for key in set(_comparable_keys(binding, band, academic) + _comparable_keys(None, band, academic)):
                groups.setdefault(key, []).append(value["value_cents"])
    stamp = timezone.now()
    bases: Counter[str] = Counter()
    rows: list[BookValue] = []
    for book_id, value in appraised.items():
        if value is None:
            binding, band, academic = traits[book_id]
            key = next((k for k in _comparable_keys(binding, band, academic) if len(groups.get(k, [])) >= SIMILAR_MIN),
                       (ANY, None, None))
            pool = sorted(groups.get(key, []))
            if not pool:
                continue
            quartiles = statistics.quantiles(pool, n=4) if len(pool) >= 2 else [pool[0], pool[0], pool[0]]
            aside = sorted((p for p in points[book_id] if p.kind == "market" and TIER_OF[p.relation] == "edition"),
                           key=lambda p: p.cents)
            label = _comparable_label(*key, currency)
            value = {"value_cents": _median(pool), "low_cents": round(quartiles[0]), "high_cents": round(quartiles[2]),
                     "basis": "similar", "confidence": "low", "points": 0, "offers": 0,
                     "explanation": f"No used copy on offer for this book or its editions: the median market value of the "
                                    f"{len(pool):,} {label} (the middle half of them lie between the low and high figures)."
                                    + _set_aside(aside, currency),
                     "detail": {"pool": len(pool), "binding": None if key[0] == ANY else key[0],
                                "list_band": list(LIST_BANDS[key[1]]) if key[1] is not None else None,
                                "academic": key[2], "set_aside": [asdict(p) for p in aside]}}
        rows.append(BookValue(book_id=book_id, value_cents=value["value_cents"], low_cents=value["low_cents"],
                              high_cents=value["high_cents"], currency=currency, basis=value["basis"], confidence=value["confidence"],
                              points=value["points"], offers=value["offers"], explanation=value["explanation"],
                              detail=value["detail"], base_cents=base_cents, computed_at=stamp))
        bases[value["basis"]] += 1
    with transaction.atomic():
        serialized("book_values")
        BookValue.objects.all().delete()
        BookValue.objects.bulk_create(rows, batch_size=1000)
    from . import rarity  # rarity reads the values just written

    return {"valued": sum(bases.values()), "by_basis": dict(bases), "base_cents": base_cents, "rarity": rarity.assess(currency=currency)}


def serialized(name: str) -> None:
    """Inside a transaction: wait for any other one rebuilding ``name`` (``book_values``, ``book_rarity``) to
    finish first, so two rebuilds (a command and the API's refresh) never interleave their delete and insert."""
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"bookstore.{name}"])


# ---------------------------------------------------------------- reading

def value_of(book_id: int) -> dict[str, Any] | None:
    """A book's estimated retail value (``book_values`` as a dict), or None."""
    return BookValue.objects.filter(book_id=book_id).values().first()


def _card_price(book_id: int) -> dict[str, Any] | None:
    """What the shop's own inventory card says it charged: the list price, and when copies came in."""
    from ..intake.models import Scan

    for raw in Scan.objects.filter(book_id=book_id, source="card").order_by("id").values_list("raw", flat=True):
        card = raw.get("card") if isinstance(raw, dict) else None
        if isinstance(card, dict) and card.get("list_price_cents"):
            received = [r.get("date_iso") for r in card.get("received") or [] if isinstance(r, dict) and r.get("date_iso")]
            return {"list_price_cents": card["list_price_cents"], "received": received[0] if received else None}
    return None


def book_market(book_id: int) -> dict[str, Any]:
    """Everything the market said about a book: its value, the latest price from each source for each
    ISBN, the history of those prices, and the shop's own price on its card."""
    from . import rarity

    relation_of = dict(isbns_for(book_id))
    editions = {e["isbn13"]: {"title": e["title"], "publisher": e["publisher"], "year": e["published_year"], "format": e["physical_format"]}
                for e in BookEdition.objects.filter(book_id=book_id, isbn13__isnull=False)
                .values("isbn13", "title", "publisher", "published_year", "physical_format")}
    order = {r: i for i, r in enumerate(("confirmed", "probable", "edition", "work", "title"))}

    def shown(row: dict[str, Any]) -> dict[str, Any]:
        quote = {k: v for k, v in row.items() if k != "book_id"}
        quote["source_name"] = SOURCE_NAMES.get(row["source"], row["source"])
        quote["relation"] = relation_of.get(row["isbn13"], "work") if row["isbn13"] else "title"
        quote["edition"] = editions.get(row["isbn13"])
        return quote

    latest = sorted((shown(r) for r in _latest(list(relation_of), [book_id])),
                    key=lambda q: (order[q["relation"]], q["isbn13"] or "", q["source"]))
    history = []
    if relation_of:
        history = list(MarketQuote.objects.filter(isbn13__in=list(relation_of), found=True).order_by("-fetched_at", "-id")
                       .values("source", "isbn13", "fetched_at", "used_cents", "new_cents", "market_cents", "used_offers")[:HISTORY_LIMIT])
    return {"value": value_of(book_id), "quotes": latest, "history": history, "card": _card_price(book_id),
            "isbns": [{"isbn13": i, "relation": r} for i, r in relation_of.items()], "rarity": rarity.rarity_of(book_id)}


def _rows(sql: str) -> list[tuple]:
    with connection.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def summary(*, top: int = 20) -> dict[str, Any]:
    """The market across the catalog: how much is priced and from where, what it is worth, the books worth
    most (of those valued from market prices with medium or high confidence), and the ones that read rare."""
    from . import rarity
    from .models import BookRarity

    totals = BookValue.objects.aggregate(n=Count("pk"), v=Coalesce(Sum("value_cents"), 0), b=Coalesce(Sum("base_cents"), 0),
                                         t=Coalesce(Sum("total_cents"), 0), base=Max("base_cents"))
    by_basis = {r["basis"]: {"books": r["n"], "value_cents": r["v"], "total_cents": r["t"]}
                for r in BookValue.objects.values("basis").annotate(n=Count("pk"), v=Sum("value_cents"), t=Sum("total_cents")).order_by("basis")}
    by_confidence = {r["confidence"]: r["n"] for r in BookValue.objects.values("confidence").annotate(n=Count("pk")).order_by("confidence")}
    values = list(BookValue.objects.exclude(basis="similar").order_by("value_cents").values_list("value_cents", flat=True))
    # a source "found" a price for an ISBN (or a title search) when its latest answer about it found one
    found = dict(_rows(
        """SELECT q.source, COUNT(*) FROM market_quotes q JOIN
             (SELECT DISTINCT ON (source, COALESCE(isbn13, 'book:' || book_id)) id FROM market_quotes
               ORDER BY source, COALESCE(isbn13, 'book:' || book_id), id DESC) latest ON latest.id = q.id
           WHERE q.found GROUP BY q.source"""))
    sources = [{"source": source, "name": SOURCE_NAMES.get(source, source), "asked": asked, "found": found.get(source, 0),
                "quotes": quotes, "last_fetched": last}
               for source, asked, quotes, last in _rows(
                   """SELECT source, COUNT(DISTINCT COALESCE(isbn13, 'book:' || book_id)), COUNT(*), MAX(fetched_at)
                      FROM market_quotes GROUP BY source ORDER BY source""")]
    [(copies, stock_value, stock_total)] = _rows(
        """SELECT COUNT(*), COALESCE(SUM(v.value_cents), 0), COALESCE(SUM(v.total_cents), 0) FROM copies c
           JOIN book_values v ON v.book_id = c.book_id WHERE c.status = 'in_stock'""")
    best = [{"book_id": v.book_id, "title": v.book.title, "value_cents": v.value_cents, "low_cents": v.low_cents, "high_cents": v.high_cents,
             "basis": v.basis, "confidence": v.confidence, "base_cents": v.base_cents, "total_cents": v.total_cents}
            for v in BookValue.objects.exclude(basis="similar").exclude(confidence="low").select_related("book")
            .order_by("-value_cents", "book__sort_title")[:top]]
    for item in best:
        item["authors"] = authors_of(item["book_id"])
    levels = dict(BookRarity.objects.filter(level__in=rarity.LEVELS).values("level").annotate(n=Count("pk")).values_list("level", "n"))
    return {
        "books": Book.objects.count(), "valued": totals["n"], "value_cents": totals["v"],
        "base_cents": totals["base"] or 0, "base_total_cents": totals["b"], "total_cents": totals["t"],
        "priced_by_market": sum(v["books"] for k, v in by_basis.items() if k != "similar"),
        "median_cents": _median(values), "by_basis": by_basis, "by_confidence": by_confidence, "sources": sources,
        "in_stock": {"copies": copies, "value_cents": stock_value, "total_cents": stock_total}, "top": best,
        "rarity": {level: levels.get(level, 0) for level in rarity.LEVELS},
        "rare": rarity.rarest(limit=top),
    }
