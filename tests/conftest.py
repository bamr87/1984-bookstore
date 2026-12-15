"""Shared fixtures. No test touches the network: providers answer from ``FakeWeb`` through httpx's
MockTransport, so the real request building and response parsing still run. Every test runs against
Postgres (``tools/test.sh`` starts a throwaway one), each in a transaction that is rolled back."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from rest_framework.test import APIClient

from bookstore.conf import Settings

ROOT = Path(__file__).resolve().parent.parent
LEGACY = ROOT / "legacy"


@pytest.fixture(autouse=True)
def _db_and_folder(db, tmp_path, monkeypatch):
    """Every test may use the database and runs in its own folder."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def shop_settings() -> Settings:
    """Settings for domain code that takes them: no waiting between requests, Open Library only."""
    return Settings(app_env="test", request_interval=0.0, providers=("openlibrary",))


def _with_role(user, role: str):
    from django.contrib.auth.models import Group

    user.groups.add(Group.objects.get(name=role))
    return user


@pytest.fixture
def staff(django_user_model):
    """A clerk: sells at the till and takes payments; cannot refund."""
    return _with_role(django_user_model.objects.create_user("clerk@example.com", "a long test password", is_staff=True, name="Clerk"), "Clerk")


@pytest.fixture
def manager(django_user_model):
    """A manager: everything in the shop, refunds included."""
    return _with_role(django_user_model.objects.create_user("manager@example.com", "a long test password", is_staff=True, name="Manager"), "Manager")


@pytest.fixture
def cataloguer(django_user_model):
    return _with_role(django_user_model.objects.create_user("cards@example.com", "a long test password", is_staff=True, name="Cards"), "Cataloguer")


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_superuser("owner@example.com", "a long test password", name="Owner")


@pytest.fixture
def api(staff) -> APIClient:
    """An API client signed in as a staff member."""
    client = APIClient()
    client.force_authenticate(staff)
    return client


@pytest.fixture
def as_user():
    """An API client signed in as the given user."""
    def make(user) -> APIClient:
        client = APIClient()
        client.force_authenticate(user)
        return client

    return make


@pytest.fixture
def anon() -> APIClient:
    return APIClient()


def ol_doc(title: str, authors: list[str], key: str, *, year: int | None = None, editions: int = 10, subjects: list[str] | None = None) -> dict[str, Any]:
    return {"key": key, "title": title, "author_name": authors, "first_publish_year": year, "edition_count": editions,
            "subject": subjects or [], "publisher": ["Penguin"], "language": ["eng"], "cover_i": 123}


def ol_edition(isbn13: str, title: str, authors: list[str], *, year: str = "2003", subjects: list[str] | None = None) -> dict[str, Any]:
    return {f"ISBN:{isbn13}": {
        "key": f"/books/OL{isbn13[-6:]}M", "title": title, "authors": [{"name": a} for a in authors],
        "publishers": [{"name": "Penguin Books"}], "publish_date": year, "number_of_pages": 480,
        "identifiers": {"isbn_13": [isbn13]}, "subjects": [{"name": s} for s in (subjects or [])],
        "cover": {"medium": "https://covers.openlibrary.org/b/id/1-M.jpg"},
    }}


class FakeWeb:
    """A tiny Open Library: editions by ISBN, works searchable by title / author / free text, and its
    price lookup (Better World Books' offers); and a tiny eBay Browse API (a token, a listing search)."""

    def __init__(self) -> None:
        self.editions: dict[str, dict[str, Any]] = {}
        self.works: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.fail_with: int | None = None
        self.prices: dict[str, dict[str, Any]] = {}          # ISBN -> Open Library's /prices.json answer
        self.listings: dict[str, list[dict[str, Any]]] = {}  # eBay search text -> item summaries
        self.tokens = 0

    def offer(self, isbn13: str, *, used: str | None = None, used_qty: int = 0, new: str | None = None, new_qty: int = 0,
              market: str | None = None) -> None:
        """Better World Books' offer for an ISBN, as Open Library's price lookup gives it."""
        self.prices[isbn13] = {"amazon": {}, "betterworldbooks": {
            "url": f"http://www.anrdoezrs.net/links/8196539/type/dlg/http://www.betterworldbooks.com/-id-{isbn13}", "isbn": isbn13,
            "market_price": f"${market}" if market else None, "price": f"${used} (used)" if used else None, "price_amt": used,
            "qlt": "used" if used else None, "new_price": new or "0.00", "new_qty": new_qty, "used_price": used or "0.00", "used_qty": used_qty}}

    def listing(self, query: str, price: str, *, condition_id: str = "3000", title: str = "A listed book") -> None:
        self.listings.setdefault(query, []).append({
            "itemId": f"v1|{len(self.listings[query])}|0", "title": title, "price": {"value": price, "currency": "USD"},
            "condition": "New" if condition_id == "1000" else "Used", "conditionId": condition_id,
            "itemWebUrl": "https://www.ebay.com/itm/1"})

    def edition(self, isbn13: str, title: str, authors: list[str], **kw: Any) -> None:
        self.editions.update(ol_edition(isbn13, title, authors, **kw))

    def work(self, title: str, authors: list[str], key: str, **kw: Any) -> None:
        self.works.append(ol_doc(title, authors, key, **kw))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"error": "nope"})
        params = dict(request.url.params)
        if request.url.path == "/prices.json":
            isbn13 = params["isbn"]
            return httpx.Response(200, json=self.prices.get(isbn13) or {"amazon": {}, "betterworldbooks": {
                "isbn": isbn13, "market_price": None, "price": None, "new_price": "0.00", "new_qty": 0, "used_price": "0.00", "used_qty": 0}})
        if request.url.path == "/identity/v1/oauth2/token":
            self.tokens += 1
            assert request.headers["Authorization"].startswith("Basic ") and b"client_credentials" in request.content
            return httpx.Response(200, json={"access_token": "fake-token", "expires_in": 7200, "token_type": "Application Access Token"})
        if request.url.path == "/buy/browse/v1/item_summary/search":
            if request.headers.get("Authorization") != "Bearer fake-token":
                return httpx.Response(401, json={"errors": [{"message": "Invalid access token"}]})
            items = self.listings.get(params["q"], [])
            return httpx.Response(200, json={"total": len(items), "limit": 50, "itemSummaries": items} if items else {"total": 0, "limit": 50})
        if request.url.path == "/api/books":
            key = params["bibkeys"]
            return httpx.Response(200, json={key: self.editions[key]} if key in self.editions else {})
        if request.url.path == "/search.json":
            def has(text: str, words: str) -> bool:
                return all(w in text.lower() for w in words.lower().replace(",", " ").split() if len(w) > 2)

            docs = []
            for doc in self.works:
                names = " ".join(doc["author_name"])
                if "q" in params and not (has(doc["title"] + " " + names, params["q"]) or has(params["q"], doc["title"])):
                    continue
                if "title" in params and not has(doc["title"], params["title"]):
                    continue
                if "author" in params and not has(names, params["author"]):
                    continue
                docs.append(doc)
            return httpx.Response(200, json={"numFound": len(docs), "docs": docs[: int(params.get("limit", 5))]})
        return httpx.Response(404, json={})


@pytest.fixture
def web() -> FakeWeb:
    return FakeWeb()


@pytest.fixture
def http(web) -> httpx.Client:
    """An httpx client whose every request FakeWeb answers."""
    return httpx.Client(transport=httpx.MockTransport(web.handler), base_url="https://openlibrary.org")


@pytest.fixture
def library(web: FakeWeb) -> FakeWeb:
    """The handful of books the 2023 cards were about."""
    web.edition("9780141439808", "Mansfield Park", ["Jane Austen"], subjects=["Fiction", "Love stories, English"])
    web.work("Mansfield Park", ["Jane Austen"], "/works/OL66530W", year=1814, editions=1100, subjects=["Fiction", "Love stories, English"])
    web.work("Pride and Prejudice", ["Jane Austen"], "/works/OL66554W", year=1813, editions=3000, subjects=["Fiction", "Courtship"])
    web.work("Watership Down", ["Richard Adams"], "/works/OL262758W", year=1972, editions=200, subjects=["Fantasy fiction", "Rabbits"])
    web.work("Watership Down", ["Martin Rosen"], "/works/OL999W", year=1978, editions=2)
    web.work("Lytton Strachey", ["Michael Holroyd"], "/works/OL1W", year=1967, editions=20, subjects=["Biography"])
    web.work("The Negro American", ["Daedalus"], "/works/OL2W", year=1966, editions=1)
    web.work("Marriage of True Minds", ["George Spater"], "/works/OL3W", year=1977, editions=3)
    return web


def legacy_json(name: str = "pg_2379.json") -> dict[str, Any]:
    return json.loads((LEGACY / "test" / "2adbb1321d218103" / name).read_text(encoding="utf-8"))
