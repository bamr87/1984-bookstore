"""Metadata providers: Open Library (no key) and Google Books (optional key).

``Lookup`` is the one door to them: it caches every response in the database (``LookupCache``), spaces
requests out (Open Library asks clients to be gentle), honours offline mode, and turns failures into an
empty answer plus a logged warning rather than an exception, so one bad response never stops a batch.

With a local Open Library mirror (``BOOKSTORE_OPENLIBRARY_MIRROR``, see ``mirror.py``) every Open
Library question is answered from it instead: the same data, without the network or the wait.

A Lookup is cheap: the command line makes one per run, the web app one per request. The pace between
requests is kept per process, so concurrent requests still wait their turn.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Iterator
from urllib.parse import urlencode

import httpx
from django.db import DataError, transaction
from django.utils import timezone

from ..conf import Settings, current
from ..core import isbn as isbnlib
from ..core.errors import Unavailable
from ..core.records import Candidate
from .mirror import Mirror
from .models import LookupCache

log = logging.getLogger("bookstore.enrich")

OPEN_LIBRARY = "https://openlibrary.org"
GOOGLE_BOOKS = "https://www.googleapis.com/books/v1/volumes"
SEARCH_FIELDS = "key,title,subtitle,author_name,first_publish_year,publisher,cover_i,subject,number_of_pages_median,language,edition_count"
# A cache key past this length (a long title, URL-encoded) is kept as its hash: a btree index entry has a size limit.
MAX_KEY = 1000


def _year(value: Any) -> int | None:
    match = re.search(r"\b(1[4-9]\d\d|20\d\d)\b", str(value or ""))
    return int(match.group(1)) if match else None


class _Pace:
    """The process's clock for provider requests: one at a time, ``interval`` seconds apart."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self, interval: float) -> None:
        with self.lock:
            wait = interval - (time.monotonic() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()


PACE = _Pace()


def http_client(settings: Settings) -> httpx.Client:
    """The HTTP client a Lookup asks the providers through (tests replace it with one answered by FakeWeb)."""
    return httpx.Client(timeout=settings.http_timeout, headers={"User-Agent": settings.user_agent}, follow_redirects=True)


def cache_key(url: str, params: dict[str, Any]) -> str:
    """The request as the cache knows it: the URL and its sorted parameters, never the API key."""
    key = f"{url}?{urlencode(sorted((k, v) for k, v in params.items() if k != 'key'))}"
    if len(key) > MAX_KEY:
        key = "sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    return key


class Lookup:
    def __init__(self, settings: Settings | None = None, client: httpx.Client | None = None):
        self.settings = settings or current()
        self._own_client = client is None
        self.client = client or http_client(self.settings)
        self.refresh = False   # True: ask the providers again even when the cache has an answer
        self.requests = 0
        self.cache_hits = 0
        self.errors: list[str] = []
        # Google Books' anonymous quota is shared by every keyless client and is usually spent: use it
        # only with a key. A provider that answers 429/403 is left alone for the rest of the session.
        self.disabled: set[str] = set() if self.settings.google_books_api_key else {"googlebooks"}
        self.mirror: Mirror | None = None
        if self.settings.openlibrary_mirror:
            try:
                self.mirror = Mirror(self.settings.openlibrary_mirror)
            except FileNotFoundError as exc:
                self.close()
                raise Unavailable(f"BOOKSTORE_OPENLIBRARY_MIRROR names no mirror file: {self.settings.openlibrary_mirror}",
                                  code="mirror.unavailable") from exc
        self.mirror_hits = 0

    def __enter__(self) -> "Lookup":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _enabled(self, provider: str) -> bool:
        return provider in self.settings.providers and provider not in self.disabled

    # -- plumbing -------------------------------------------------------------------------------
    def _get_json(self, url: str, params: dict[str, Any], provider: str = "openlibrary") -> Any | None:
        key = cache_key(url, params)
        cached = LookupCache.objects.filter(key=key).first()
        if cached is not None and not (self.refresh and not self.settings.offline):
            if self.settings.offline or timezone.now() - cached.fetched_at < timedelta(days=self.settings.cache_days):
                self.cache_hits += 1
                return cached.payload
        if self.settings.offline:
            return None
        PACE.wait(self.settings.request_interval)
        try:
            self.requests += 1
            response = self.client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            message = f"{provider}: HTTP {status}" if status else f"{provider}: {type(exc).__name__}: {exc}"
            self.errors.append(message[:300])
            if status in (403, 429):
                self.disabled.add(provider)
                message += f" — {provider} is skipped for the rest of this run"
            log.warning("lookup failed: %s", message, extra={"provider": provider, "status": status})
            return None
        self._keep(key, payload)
        return payload

    def _keep(self, key: str, payload: Any) -> None:
        """Cache an answer (one statement, so two requests asking at once cannot collide)."""
        try:
            with transaction.atomic():
                LookupCache.objects.bulk_create([LookupCache(key=key, payload=payload, fetched_at=timezone.now())],
                                                update_conflicts=True, unique_fields=["key"], update_fields=["payload", "fetched_at"])
        except DataError:
            # Postgres refuses some text that JSON allows (a NUL character): the answer is still used, only not kept.
            log.warning("lookup answer not cached: the database refused its text", extra={"key": key[:200]})

    @contextmanager
    def refreshing(self) -> Iterator[None]:
        """Within this block, cached answers are re-asked (and the cache updated)."""
        before, self.refresh = self.refresh, True
        try:
            yield
        finally:
            self.refresh = before

    def close(self) -> None:
        if self._own_client:
            self.client.close()
        if self.mirror is not None:
            self.mirror.close()

    def _from_mirror(self, rows: list) -> list[Candidate]:
        assert self.mirror is not None
        self.mirror_hits += 1
        return [self.mirror.candidate(r) for r in rows]

    # -- the two questions ----------------------------------------------------------------------
    def by_isbn(self, isbn: str) -> list[Candidate]:
        """The edition behind an ISBN, from each provider that knows it."""
        isbn13 = isbnlib.normalize(isbn)
        if not isbn13:
            return []
        out: list[Candidate] = []
        if self._enabled("openlibrary") and self.mirror is not None:
            self.mirror_hits += 1
            found = self.mirror.isbn_candidate(isbn13)
            out += [found] if found else []
        elif self._enabled("openlibrary"):
            out += self._openlibrary_isbn(isbn13)
        if self._enabled("googlebooks") and not out:
            out += self._google(f"isbn:{isbn13}", isbn13=isbn13)
        return out

    def search(self, title: str | None, author: str | None, *, limit: int = 5) -> list[Candidate]:
        """Works matching a title and/or author. Never returns an ISBN: a work has many editions."""
        title, author = (title or "").strip(), (author or "").strip()
        if not title and not author:
            return []
        out: list[Candidate] = []
        if self._enabled("openlibrary") and self.mirror is not None:
            out += self._from_mirror(self.mirror.search_works(title, author, limit=limit))
        elif self._enabled("openlibrary"):
            params: dict[str, Any] = {"limit": limit, "fields": SEARCH_FIELDS}
            if title and author:
                params.update(title=title, author=author)
            else:
                params["q"] = title or author
            out += self._openlibrary_search(params)
        if self._enabled("googlebooks") and not out:
            query = " ".join(x for x in (f"intitle:{title}" if title else "", f"inauthor:{author}" if author else "") if x)
            out += self._google(query, limit=limit)
        return out

    def general(self, text: str, *, limit: int = 5) -> list[Candidate]:
        """Free-text search, for records where it is unclear which part is the title."""
        text = text.strip()
        if not text or not self._enabled("openlibrary"):
            return []
        if self.mirror is not None:
            return self._from_mirror(self.mirror.general(text, limit=limit))
        return self._openlibrary_search({"q": text, "limit": limit, "fields": SEARCH_FIELDS})

    def by_author(self, author: str, *, limit: int = 25) -> list[Candidate]:
        """An author's works, for records whose title is misread beyond what a title search forgives."""
        author = author.strip()
        if not author or not self._enabled("openlibrary"):
            return []
        if self.mirror is not None:
            return self._from_mirror(self.mirror.by_author(author, limit=limit))
        return self._openlibrary_search({"author": author, "limit": limit, "fields": SEARCH_FIELDS})

    # -- Open Library ---------------------------------------------------------------------------
    def _openlibrary_isbn(self, isbn13: str) -> list[Candidate]:
        data = self._get_json(f"{OPEN_LIBRARY}/api/books", {"bibkeys": f"ISBN:{isbn13}", "format": "json", "jscmd": "data"})
        book = (data or {}).get(f"ISBN:{isbn13}")
        if not book:
            return []
        ids = book.get("identifiers") or {}
        cover = book.get("cover") or {}
        work_key = None
        if book.get("key"):
            work_key = f"openlibrary:{book['key']}"
        return [Candidate(
            provider="openlibrary",
            title=book.get("title") or "",
            subtitle=book.get("subtitle"),
            authors=[a.get("name") for a in book.get("authors") or [] if a.get("name")],
            isbn13=isbn13,
            isbn10=(ids.get("isbn_10") or [isbnlib.to_isbn10(isbn13)])[0],
            publisher=", ".join(p.get("name") for p in book.get("publishers") or [] if p.get("name")) or None,
            year=_year(book.get("publish_date")),
            pages=book.get("number_of_pages"),
            subjects=[s.get("name") for s in book.get("subjects") or [] if s.get("name")][:25],
            cover_url=cover.get("medium") or cover.get("large"),
            work_key=work_key,
        )]

    def _openlibrary_search(self, params: dict[str, Any]) -> list[Candidate]:
        data = self._get_json(f"{OPEN_LIBRARY}/search.json", params)
        out = []
        for doc in (data or {}).get("docs") or []:
            if not doc.get("title"):
                continue
            out.append(Candidate(
                provider="openlibrary",
                title=doc["title"],
                subtitle=doc.get("subtitle"),
                authors=list(doc.get("author_name") or [])[:6],
                # A work's publishers are every edition's; naming one would be a guess, so none is named.
                year=doc.get("first_publish_year"),
                pages=doc.get("number_of_pages_median"),
                language=(doc.get("language") or [None])[0],
                subjects=list(doc.get("subject") or [])[:25],
                cover_url=f"https://covers.openlibrary.org/b/id/{doc['cover_i']}-M.jpg" if doc.get("cover_i") else None,
                work_key=f"openlibrary:{doc['key']}" if doc.get("key") else None,
                edition_count=doc.get("edition_count"),
            ))
        return out

    # -- Google Books ---------------------------------------------------------------------------
    def _google(self, query: str, *, limit: int = 5, isbn13: str | None = None) -> list[Candidate]:
        params: dict[str, Any] = {"q": query, "maxResults": limit, "printType": "books"}
        if self.settings.google_books_api_key:
            params["key"] = self.settings.google_books_api_key
        data = self._get_json(GOOGLE_BOOKS, params, provider="googlebooks")
        out = []
        for item in (data or {}).get("items") or []:
            info = item.get("volumeInfo") or {}
            if not info.get("title"):
                continue
            ids = {i.get("type"): i.get("identifier") for i in info.get("industryIdentifiers") or []}
            found13 = isbnlib.normalize(ids.get("ISBN_13") or ids.get("ISBN_10"))
            if isbn13 and found13 != isbn13:
                continue
            images = info.get("imageLinks") or {}
            out.append(Candidate(
                provider="googlebooks",
                title=info["title"],
                subtitle=info.get("subtitle"),
                authors=list(info.get("authors") or []),
                # Only an ISBN lookup pins the edition; a title search names the work.
                isbn13=found13 if isbn13 else None,
                isbn10=isbnlib.to_isbn10(found13) if (isbn13 and found13) else None,
                publisher=info.get("publisher"),
                year=_year(info.get("publishedDate")),
                pages=info.get("pageCount"),
                language=info.get("language"),
                subjects=list(info.get("categories") or []),
                description=info.get("description"),
                cover_url=(images.get("thumbnail") or "").replace("http://", "https://") or None,
                work_key=f"googlebooks:{item['id']}" if item.get("id") else None,
            ))
        return out
