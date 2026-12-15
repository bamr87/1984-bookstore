"""Fixtures for the market, text from inside the books, AI, the graph and the MCP server.

Ollama is faked with httpx's MockTransport: embeddings are a bag of hashed words (so texts that share
words are close), and the chat model answers by citing the first book in its context plus one it was
never given, which the answer must not keep.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from typing import Any

import httpx
import pytest

from bookstore.catalog.models import BookEdition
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


@pytest.fixture
def editions_port():
    """``bookstore.enrich.editions``, for tests that stand in one of its lookups (another work's records)."""
    from bookstore.enrich import editions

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
