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
import sqlite3
import statistics
import threading
import time
from collections import Counter
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Iterable
from urllib.parse import quote_plus

import httpx
from rapidfuzz import fuzz

from . import money
from .catalog import authors_of
from .config import Settings
from .db import dumps, loads, log_event, now, transaction
from .text import fold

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
    fetched_at: str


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
        listings=len(every), currency=(currency or "USD").upper(),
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


def _published_by(conn: sqlite3.Connection, book_id: int) -> int | None:
    from .enrich.editions import CardEvidence, cards_for_book

    return CardEvidence.from_cards(cards_for_book(conn, book_id)).published_by


def isbns_for(conn: sqlite3.Connection, book_id: int, mirror: Any = None, *, deeper: bool = False) -> list[tuple[str, str]]:
    """The ISBNs that can price a book, closest first, with how each relates to it. With ``deeper``, a
    book the market has not priced yet also gets more editions of its work, from all its records."""
    row = conn.execute("SELECT isbn13, work_key FROM books WHERE id = ?", (book_id,)).fetchone()
    if row is None:
        return []
    out: dict[str, str] = {}
    if row["isbn13"]:
        out[row["isbn13"]] = "confirmed"
    for e in conn.execute("SELECT isbn13, probable, confirmed FROM book_editions WHERE book_id = ? AND isbn13 IS NOT NULL "
                          "ORDER BY confirmed DESC, probable DESC, rank", (book_id,)):
        out.setdefault(e["isbn13"], "confirmed" if e["confirmed"] else "probable" if e["probable"] else "edition")
    for r in conn.execute("SELECT isbn13 FROM market_isbns WHERE book_id = ? AND relation = 'work' ORDER BY rowid", (book_id,)):
        out.setdefault(r["isbn13"], "work")
    if mirror is not None and row["work_key"]:
        unpriced = deeper and conn.execute(
            "SELECT 1 FROM book_values WHERE book_id = ? AND basis != 'similar'", (book_id,)).fetchone() is None
        if unpriced or not out:
            from .enrich.editions import sibling_works

            keys = [row["work_key"], *(sibling_works(mirror, row["work_key"]) if unpriced else [])]
            for isbn13 in _work_isbns(mirror, keys, by=_published_by(conn, book_id), n=DEEPER_ISBNS if unpriced else MIRROR_ISBNS,
                                      skip=out):
                out.setdefault(isbn13, "work")
    return list(out.items())


# ---------------------------------------------------------------- collecting

def _fresh(conn: sqlite3.Connection, source: str, cutoff: str, *, isbn13: str | None = None, book_id: int | None = None) -> bool:
    if isbn13:
        sql, key = "SELECT 1 FROM market_quotes WHERE source = ? AND isbn13 = ? AND fetched_at >= ? LIMIT 1", isbn13
    else:
        sql, key = "SELECT 1 FROM market_quotes WHERE source = ? AND book_id = ? AND isbn13 IS NULL AND fetched_at >= ? LIMIT 1", book_id
    return conn.execute(sql, (source, key, cutoff)).fetchone() is not None


def store(conn: sqlite3.Connection, quote: Quote, *, at: str | None = None) -> int:
    cur = conn.execute(
        """INSERT INTO market_quotes (source, isbn13, book_id, query, found, used_cents, used_offers, new_cents, new_offers,
                                      market_cents, low_cents, median_cents, high_cents, listings, currency, url, raw, fetched_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (quote.source, quote.isbn13, quote.book_id, quote.query, int(quote.found), quote.used_cents, quote.used_offers,
         quote.new_cents, quote.new_offers, quote.market_cents, quote.low_cents, quote.median_cents, quote.high_cents,
         quote.listings, quote.currency, quote.url, dumps(quote.raw) or "{}", at or now()),
    )
    return int(cur.lastrowid)


def collect(conn: sqlite3.Connection, market: Market, *, book_ids: Iterable[int] | None = None, mirror: Any = None,
            refresh: bool = False, deeper: bool = False, limit: int | None = None, progress: Callable[[int, int], None] | None = None,
            lock: AbstractContextManager[Any] | None = None) -> dict[str, Any]:
    """Ask each market source about every book's ISBNs (and eBay, by title, about a book with none),
    skipping what was asked within ``market_max_age_days`` unless ``refresh``; then value every book again.
    ``deeper`` (with the mirror) also asks about up to ``DEEPER_ISBNS`` more editions of each book the
    market has not priced yet; they are kept, and asked again on later runs.

    ``lock`` (the web app's connection lock) is held around the database work only, never while a
    source is being asked."""
    held = lock if lock is not None else nullcontext()
    one_book = book_ids is not None
    with held:
        plan = _plan(conn, market, book_ids, mirror, refresh, deeper)
    jobs, waiting = plan["jobs"], 0
    if limit is not None:
        waiting, jobs = max(0, len(jobs) - limit), jobs[:limit]
    asked = found = 0
    for n, (source, isbn13, book) in enumerate(jobs, 1):
        if source not in market.disabled:
            quote = market.ask(source, isbn13, book)
            if quote is not None:
                with held:
                    store(conn, quote)
                asked += 1
                found += int(quote.found)
        if progress:
            progress(n, len(jobs))
    with held:
        valued = value_books(conn, currency=market.settings.currency, base_cents=market.settings.base_price_cents)
        ids = plan["ids"]
        log_event(conn, "market.collected", book_id=ids[0] if one_book and len(ids) == 1 else None,
                  sources=plan["sources"], asked=asked, found=found, valued=valued["valued"])
    return {"books": len(plan["ids"]), "isbns": plan["isbns"], "sources": plan["sources"], "asked": asked, "found": found,
            "fresh": plan["fresh"], "waiting": waiting, "requests": market.requests, "errors": market.errors[-10:],
            "unavailable": market.unavailable(), **valued}


def _plan(conn: sqlite3.Connection, market: Market, book_ids: Iterable[int] | None, mirror: Any, refresh: bool,
          deeper: bool = False) -> dict[str, Any]:
    """Record which ISBNs price which book, and list what to ask: (source, ISBN, or the book for a title search)."""
    ids = list(book_ids) if book_ids is not None else [r["id"] for r in conn.execute("SELECT id FROM books ORDER BY id")]
    pairs: dict[int, list[tuple[str, str]]] = {}
    with transaction(conn):
        for book_id in ids:
            pairs[book_id] = isbns_for(conn, book_id, mirror, deeper=deeper)
            conn.execute("DELETE FROM market_isbns WHERE book_id = ? AND relation != 'work'", (book_id,))
            conn.executemany("INSERT INTO market_isbns (book_id, isbn13, relation) VALUES (?, ?, ?) "
                             "ON CONFLICT (book_id, isbn13) DO UPDATE SET relation = excluded.relation",
                             [(book_id, isbn13, relation) for isbn13, relation in pairs[book_id]])
    cutoff = (datetime.now(UTC) - timedelta(days=market.settings.market_max_age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sources = market.sources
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
                    if not refresh and _fresh(conn, source, cutoff, isbn13=isbn13):
                        fresh += 1
                    else:
                        jobs.append((source, isbn13, None))
            elif source == "ebay":
                if not refresh and _fresh(conn, source, cutoff, book_id=book_id):
                    fresh += 1
                else:
                    title = conn.execute("SELECT title FROM books WHERE id = ?", (book_id,)).fetchone()["title"]
                    jobs.append((source, None, {"id": book_id, "title": title, "author": (authors_of(conn, book_id) or [None])[0]}))
    return {"ids": ids, "isbns": len({i for p in pairs.values() for i, _ in p}), "sources": sources, "jobs": jobs, "fresh": fresh}


# ---------------------------------------------------------------- valuing

def _latest(conn: sqlite3.Connection, isbns: list[str], book_id: int | None) -> list[sqlite3.Row]:
    """The latest quote from each source for each ISBN, and for the book's own title searches."""
    rows: list[sqlite3.Row] = []
    if isbns:
        marks = ",".join("?" * len(isbns))
        rows += conn.execute(
            f"""SELECT q.* FROM market_quotes q WHERE q.isbn13 IN ({marks}) AND q.id =
                  (SELECT MAX(q2.id) FROM market_quotes q2 WHERE q2.isbn13 = q.isbn13 AND q2.source = q.source)""", isbns).fetchall()
    if book_id is not None:
        rows += conn.execute(
            """SELECT q.* FROM market_quotes q WHERE q.book_id = ? AND q.isbn13 IS NULL AND q.id =
                 (SELECT MAX(q2.id) FROM market_quotes q2 WHERE q2.book_id = q.book_id AND q2.isbn13 IS NULL AND q2.source = q.source)""",
            (book_id,)).fetchall()
    return rows


def _points(row: sqlite3.Row, relation: str, currency: str) -> list[Point]:
    if not row["found"] or (row["currency"] or "USD").upper() != currency.upper():
        return []
    common = {"source": row["source"], "isbn13": row["isbn13"], "relation": relation, "fetched_at": row["fetched_at"]}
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


def _book_points(conn: sqlite3.Connection, book_id: int, currency: str) -> list[Point]:
    """Every latest price that bears on a book, tagged with how close its ISBN is to the shop's copy."""
    relation_of = dict(isbns_for(conn, book_id))
    points: list[Point] = []
    for row in _latest(conn, list(relation_of), book_id):
        relation = relation_of.get(row["isbn13"], "work") if row["isbn13"] else "title"
        points += _points(row, relation, currency)
    return points


def appraise(conn: sqlite3.Connection, book_id: int, *, currency: str = "USD") -> dict[str, Any] | None:
    """A book's value from the market's used prices, or None when no used copy is on offer for it."""
    return _appraise(_book_points(conn, book_id, currency), currency)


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


def _traits(conn: sqlite3.Connection) -> dict[int, tuple[str | None, int | None, bool]]:
    rows = conn.execute(
        """SELECT b.id, b.binding, b.publisher,
                  (SELECT json_extract(s.raw, '$.card.list_price_cents') FROM scans s
                    WHERE s.book_id = b.id AND s.source = 'card' ORDER BY s.id LIMIT 1) AS list_price,
                  (SELECT json_extract(s.raw, '$.card.publisher') FROM scans s
                    WHERE s.book_id = b.id AND s.source = 'card' ORDER BY s.id LIMIT 1) AS card_publisher
           FROM books b""")
    out = {}
    for r in rows:
        price = r["list_price"] if isinstance(r["list_price"], int) else None
        band = next((i for i, (low, high) in enumerate(LIST_BANDS) if price is not None and price >= low and (high is None or price <= high)), None)
        academic = bool(ACADEMIC.search(" ".join(p for p in (r["publisher"], r["card_publisher"]) if p)))
        out[r["id"]] = (r["binding"], band, academic)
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


def value_books(conn: sqlite3.Connection, *, currency: str = "USD", base_cents: int = 0) -> dict[str, Any]:
    """Value every book again: from its prices where it has any, else from the priced books most like it. Each
    value carries the shop's base price beside it (``base_cents``); ``total_cents`` is the two added up."""
    traits = _traits(conn)
    points = {book_id: _book_points(conn, book_id, currency) for book_id in traits}
    appraised = {book_id: _appraise(points[book_id], currency) for book_id in traits}
    # every priced book's value under each group it belongs to, once: its binding's groups and the any-binding ones
    groups: dict[tuple, list[int]] = {}
    for book_id, value in appraised.items():
        if value:
            binding, band, academic = traits[book_id]
            for key in set(_comparable_keys(binding, band, academic) + _comparable_keys(None, band, academic)):
                groups.setdefault(key, []).append(value["value_cents"])
    stamp = now()
    bases: Counter[str] = Counter()
    with transaction(conn):
        conn.execute("DELETE FROM book_values")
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
            conn.execute(
                """INSERT INTO book_values (book_id, value_cents, low_cents, high_cents, currency, basis, confidence, points, offers,
                                            explanation, detail, computed_at, base_cents) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (book_id, value["value_cents"], value["low_cents"], value["high_cents"], currency, value["basis"], value["confidence"],
                 value["points"], value["offers"], value["explanation"], dumps(value["detail"]) or "{}", stamp, base_cents))
            bases[value["basis"]] += 1
    from . import rarity  # rarity reads the values just written

    return {"valued": sum(bases.values()), "by_basis": dict(bases), "base_cents": base_cents, "rarity": rarity.assess(conn, currency=currency)}


# ---------------------------------------------------------------- reading

def value_of(conn: sqlite3.Connection, book_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM book_values WHERE book_id = ?", (book_id,)).fetchone()
    if row is None:
        return None
    value = dict(row)
    value["detail"] = loads(value["detail"], {})
    return value


def _card_price(conn: sqlite3.Connection, book_id: int) -> dict[str, Any] | None:
    """What the shop's own inventory card says it charged: the list price, and when copies came in."""
    for row in conn.execute("SELECT raw FROM scans WHERE book_id = ? AND source = 'card' ORDER BY id", (book_id,)):
        card = (loads(row["raw"], {}) or {}).get("card") or {}
        if card.get("list_price_cents"):
            received = [r.get("date_iso") for r in card.get("received") or [] if r.get("date_iso")]
            return {"list_price_cents": card["list_price_cents"], "received": received[0] if received else None}
    return None


def book_market(conn: sqlite3.Connection, book_id: int) -> dict[str, Any]:
    """Everything the market said about a book: its value, the latest price from each source for each
    ISBN, the history of those prices, and the shop's own price on its card."""
    relation_of = dict(isbns_for(conn, book_id))
    editions = {r["isbn13"]: {"title": r["title"], "publisher": r["publisher"], "year": r["published_year"], "format": r["physical_format"]}
                for r in conn.execute("SELECT isbn13, title, publisher, published_year, physical_format FROM book_editions "
                                      "WHERE book_id = ? AND isbn13 IS NOT NULL", (book_id,))}
    order = {r: i for i, r in enumerate(("confirmed", "probable", "edition", "work", "title"))}

    def shown(row: sqlite3.Row) -> dict[str, Any]:
        quote = {k: row[k] for k in row.keys() if k not in ("raw", "book_id")}
        quote["found"] = bool(row["found"])
        quote["source_name"] = SOURCE_NAMES.get(row["source"], row["source"])
        quote["relation"] = relation_of.get(row["isbn13"], "work") if row["isbn13"] else "title"
        quote["edition"] = editions.get(row["isbn13"])
        return quote

    latest = sorted((shown(r) for r in _latest(conn, list(relation_of), book_id)),
                    key=lambda q: (order[q["relation"]], q["isbn13"] or "", q["source"]))
    history = []
    if relation_of:
        marks = ",".join("?" * len(relation_of))
        history = [{"source": r["source"], "isbn13": r["isbn13"], "fetched_at": r["fetched_at"], "used_cents": r["used_cents"],
                    "new_cents": r["new_cents"], "market_cents": r["market_cents"], "used_offers": r["used_offers"]}
                   for r in conn.execute(f"SELECT * FROM market_quotes WHERE isbn13 IN ({marks}) AND found = 1 "
                                         f"ORDER BY fetched_at DESC, id DESC LIMIT ?", (*relation_of, HISTORY_LIMIT))]
    from . import rarity

    return {"value": value_of(conn, book_id), "quotes": latest, "history": history, "card": _card_price(conn, book_id),
            "isbns": [{"isbn13": i, "relation": r} for i, r in relation_of.items()], "rarity": rarity.rarity_of(conn, book_id)}


def summary(conn: sqlite3.Connection, *, top: int = 20) -> dict[str, Any]:
    """The market across the catalog: how much is priced and from where, what it is worth, the books worth
    most (of those valued from market prices with medium or high confidence), and the ones that read rare."""
    from . import rarity

    one = lambda sql, *p: conn.execute(sql, p).fetchone()[0]  # noqa: E731
    totals = conn.execute("""SELECT COUNT(*) AS n, COALESCE(SUM(value_cents), 0) AS v, COALESCE(SUM(base_cents), 0) AS b,
                                    COALESCE(SUM(total_cents), 0) AS t, MAX(base_cents) AS base FROM book_values""").fetchone()
    by_basis = {r["basis"]: {"books": r["n"], "value_cents": r["v"], "total_cents": r["t"]}
                for r in conn.execute("SELECT basis, COUNT(*) AS n, SUM(value_cents) AS v, SUM(total_cents) AS t FROM book_values GROUP BY basis")}
    by_confidence = {r["confidence"]: r["n"] for r in conn.execute("SELECT confidence, COUNT(*) AS n FROM book_values GROUP BY confidence")}
    values = [r[0] for r in conn.execute("SELECT value_cents FROM book_values WHERE basis != 'similar' ORDER BY value_cents")]
    sources = []
    for r in conn.execute(
            """SELECT source, COUNT(DISTINCT COALESCE(isbn13, 'book:' || book_id)) AS asked, COUNT(*) AS quotes, MAX(fetched_at) AS last
               FROM market_quotes GROUP BY source ORDER BY source"""):
        found = one("""SELECT COUNT(*) FROM market_quotes q JOIN
                         (SELECT MAX(id) AS id FROM market_quotes WHERE source = ? GROUP BY COALESCE(isbn13, 'book:' || book_id)) latest
                         ON latest.id = q.id WHERE q.found = 1""", r["source"])
        sources.append({"source": r["source"], "name": SOURCE_NAMES.get(r["source"], r["source"]), "asked": r["asked"],
                        "found": found, "quotes": r["quotes"], "last_fetched": r["last"]})
    stock = conn.execute("""SELECT COUNT(*) AS n, COALESCE(SUM(v.value_cents), 0) AS v, COALESCE(SUM(v.total_cents), 0) AS t FROM copies c
                            JOIN book_values v ON v.book_id = c.book_id WHERE c.status = 'in_stock'""").fetchone()
    best = [dict(r) for r in conn.execute(
        """SELECT b.id AS book_id, b.title, v.value_cents, v.low_cents, v.high_cents, v.basis, v.confidence, v.base_cents, v.total_cents
           FROM book_values v JOIN books b ON b.id = v.book_id WHERE v.basis != 'similar' AND v.confidence != 'low'
           ORDER BY v.value_cents DESC, b.sort_title LIMIT ?""", (top,))]
    for item in best:
        item["authors"] = authors_of(conn, item["book_id"])
    return {
        "books": one("SELECT COUNT(*) FROM books"), "valued": totals["n"], "value_cents": totals["v"],
        "base_cents": totals["base"] or 0, "base_total_cents": totals["b"], "total_cents": totals["t"],
        "priced_by_market": sum(v["books"] for k, v in by_basis.items() if k != "similar"),
        "median_cents": _median(values), "by_basis": by_basis, "by_confidence": by_confidence, "sources": sources,
        "in_stock": {"copies": stock["n"], "value_cents": stock["v"], "total_cents": stock["t"]}, "top": best,
        "rarity": {level: one("SELECT COUNT(*) FROM book_rarity WHERE level = ?", level) for level in ("rare", "scarce")},
        "rare": rarity.rarest(conn, limit=top),
    }
