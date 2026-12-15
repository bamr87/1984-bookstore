"""Fixtures for the market, text from inside the books, AI, the graph and the MCP server.

Ollama is faked with httpx's MockTransport: embeddings are a bag of hashed words (so texts that share
words are close), and the chat model answers by citing the first book in its context plus one it was
never given, which the answer must not keep.

Some of what these areas call belongs to other areas' ports (search, the enrich module's card
evidence, the Open Library mirror). Until a port lands its module is a contract stub: ``search_port``
and ``editions_port`` stand in for the missing functions with small, honest versions over the same
tables, and step aside once the real ones are there. Tests that need the real thing are skipped with
``needs(...)`` naming the module.
"""

from __future__ import annotations

import hashlib
import importlib
import itertools
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from bookstore.catalog.models import Book, BookEdition
from bookstore.conf import Settings
from bookstore.core.llm import Ollama
from bookstore.intake.models import Scan

DIMS = 64
_refs = itertools.count(1)


# ---------------------------------------------------------------- the catalog's evidence, made by hand

def edition(book_id: int, isbn13: str, *, rank: int = 0, probable: bool = False, confirmed: bool = False,
            publisher: str = "Ballantine Books", year: int = 1977, key: str | None = None, cover_url: str | None = None) -> BookEdition:
    """An edition ranked against a book's card (what ``bookstore enrich`` writes)."""
    return BookEdition.objects.create(
        book_id=book_id, edition_key=key or f"openlibrary:/books/OL{isbn13[-7:]}M", rank=rank, score=1.0 - rank / 10,
        probable=probable, confirmed=confirmed, isbn13=isbn13, title="An edition", publisher=publisher, published_year=year,
        physical_format="Mass Market Paperback", evidence=[], cover_url=cover_url)


def card(book_id: int | None, *, page: int | None = None, status: str = "accepted", **fields: Any) -> int:
    """An inventory card's scan under a book (what intake records for a digitized card)."""
    scan = Scan.objects.create(source="card", source_ref=f"page-{page or next(_refs)}", raw={"page": page, "card": fields},
                               parsed={"source": "card", "title": fields.get("title")}, status=status, book_id=book_id)
    return scan.id


# ---------------------------------------------------------------- a fake Ollama

def bag(text: str) -> list[float]:
    vec = [0.0] * DIMS
    for word in re.findall(r"[a-z]{3,}", text.lower()):
        vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIMS] += 1.0
    return vec


class FakeOllama:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.prompts: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append(request.url.path)
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [bag(t.split(": ", 1)[-1]) for t in body["input"]]})
        if request.url.path == "/api/chat":
            prompt = body["messages"][1]["content"]
            self.prompts.append(prompt)
            ids = re.findall(r"^\[(\d+)\]", prompt, re.M)
            return httpx.Response(200, json={"message": {"content": json.dumps(
                {"answer": f"Try [{ids[0]}]; also [999], which does not exist.", "book_ids": [int(ids[0]), 999]})}})
        return httpx.Response(404)


@pytest.fixture
def fake_ollama() -> FakeOllama:
    return FakeOllama()


@pytest.fixture
def ollama(fake_ollama: FakeOllama) -> Ollama:
    """An Ollama client on the fake."""
    settings = Settings(app_env="test", ollama_url="http://ollama.test", embed_model="nomic-embed-text")
    return Ollama(settings, client=httpx.Client(transport=httpx.MockTransport(fake_ollama.handler), base_url="http://ollama.test"))


@pytest.fixture
def ai_on(monkeypatch, ollama: Ollama, settings) -> Ollama:
    """The app's Ollama is the fake (the API and the commands ask ``library.ai.ollama`` for it)."""
    from bookstore.library import ai

    settings.SHOP = settings.SHOP.override(ollama_url="http://ollama.test", embed_model=ollama.embed_model)
    monkeypatch.setattr(ai, "ollama", lambda _settings=None: ollama)
    return ollama


# ---------------------------------------------------------------- other areas' ports, until they land

def landed(module: str, *names: str) -> bool:
    """Whether another area's port has landed: its module imports and has these names, and is not a stub."""
    try:
        mod = importlib.import_module(module)
    except ImportError:
        return False
    if not all(hasattr(mod, n) for n in names):
        return False
    if module == "bookstore.catalog.search":
        try:
            mod.parse("")
        except NotImplementedError:
            return False
    return True


def needs(module: str, *names: str):
    """Skip a test until another area's ``module`` (with ``names``) is ported."""
    return pytest.mark.skipif(not landed(module, *names), reason=f"needs {module}{' (' + ', '.join(names) + ')' if names else ''} "
                                                              "from another area's port")


def needs_command(name: str):
    """Skip a test until another area's ``bookstore NAME`` command is ported."""
    from django.core.management import get_commands

    return pytest.mark.skipif(name not in get_commands(), reason=f"needs the `bookstore {name}` command from another area's port")


def route(path: str) -> bool:
    """Whether the API serves ``path`` yet (another area's endpoints)."""
    from django.urls import Resolver404, resolve

    try:
        resolve(path)
    except Resolver404:
        return False
    return True


@dataclass
class _Query:
    text: str
    limit: int = 50
    filters: dict[str, Any] = field(default_factory=dict)


def _summary(book_id: int) -> dict[str, Any]:
    """The old ``search.summary`` shape, for what this area reads of it."""
    from bookstore.catalog.services import get_book
    from bookstore.market.rarity import rarity_of
    from bookstore.market.services import value_of

    book = get_book(book_id)
    value = value_of(book_id) or {}
    rare = rarity_of(book_id) or {}
    keep = ("id", "title", "subtitle", "isbn13", "published_year", "publisher", "binding", "cover_url", "verified", "authors", "tags")
    return {**{k: book[k] for k in keep}, "in_stock": book["stock"]["in_stock"], "value_cents": value.get("value_cents"),
            "value_basis": value.get("basis"), "value_confidence": value.get("confidence"), "base_cents": value.get("base_cents"),
            "total_cents": value.get("total_cents"), "rarity": rare.get("level"), "rarity_score": rare.get("score")}


def _search(query: _Query) -> dict[str, Any]:
    """Every word must match the catalog's search vector (the old search's AND)."""
    from django.contrib.postgres.search import SearchQuery

    books = Book.objects.all()
    if query.text.strip():
        books = books.filter(search_vector=SearchQuery(query.text, config="english", search_type="plain"))
    ids = list(books.order_by("id").values_list("id", flat=True))
    return {"items": [_summary(i) for i in ids[: query.limit]], "total": len(ids), "next_cursor": None}


@pytest.fixture
def search_port(monkeypatch):
    """``bookstore.catalog.search`` until the search port lands: words against the catalog's search vector,
    and the summary shape resolve_book, related, Ask and the MCP tools read."""
    from bookstore.catalog import search

    if landed("bookstore.catalog.search", "parse", "search", "summary"):
        return search
    monkeypatch.setattr(search, "parse", lambda text, **filters: _Query(text, filters.pop("limit", 50), filters))
    monkeypatch.setattr(search, "search", _search)
    monkeypatch.setattr(search, "summary", _summary)
    return search


@dataclass
class _CardEvidence:
    received_year: int | None = None
    carded: bool = False

    @property
    def published_by(self) -> int | None:
        return self.received_year or (1984 if self.carded else None)

    @classmethod
    def from_cards(cls, cards: list[dict[str, Any]]) -> "_CardEvidence":
        years = [int(str(r.get("date_iso"))[:4]) for c in cards for r in c.get("received") or []
                 if str(r.get("date_iso") or "")[:4].isdigit() and 1978 <= int(str(r.get("date_iso"))[:4]) <= 1984]
        return cls(min(years) if years else None, bool(cards))


def _cards_for_book(book_id: int) -> list[dict[str, Any]]:
    raws = Scan.objects.filter(book_id=book_id, source="card", status="accepted").order_by("id").values_list("raw", flat=True)
    return [r["card"] for r in raws if isinstance(r, dict) and isinstance(r.get("card"), dict)]


@pytest.fixture
def editions_port(monkeypatch):
    """``bookstore.enrich.editions`` until the enrich port lands: a card's evidence (its first receipt), the
    accepted cards behind a book, and no other records of a work."""
    from bookstore.enrich import editions

    if landed("bookstore.enrich.editions", "CardEvidence", "cards_for_book", "sibling_works"):
        return editions
    monkeypatch.setattr(editions, "CardEvidence", _CardEvidence, raising=False)
    monkeypatch.setattr(editions, "cards_for_book", _cards_for_book, raising=False)
    monkeypatch.setattr(editions, "sibling_works", lambda mirror, work_key, limit=4: [], raising=False)
    return editions


@pytest.fixture
def market_on(monkeypatch, http):
    """The app's market sources answer from FakeWeb (the API and the commands ask ``open_market`` for them)."""
    from bookstore.market import services

    monkeypatch.setattr(services, "open_market", lambda settings: services.Market(settings, client=http))
    return services


@pytest.fixture
def run(capsys):
    """Run a management command; returns (exit code, stdout + stderr)."""
    from django.core.management import CommandError, call_command

    def invoke(*args: str) -> tuple[int, str]:
        code = 0
        try:
            call_command(*args)
        except CommandError as exc:
            code = getattr(exc, "returncode", 1) or 1
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return invoke
