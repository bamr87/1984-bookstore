"""Fixtures for intake, enrichment and scanning: a Lookup answered by FakeWeb, the running shop's settings
changed for one test, a small Open Library mirror built from dump files in Open Library's own line format,
and a folder of digitized inventory cards.

Import the fixtures a module uses: ``from tests.fixtures_intake import lookup  # noqa: F401``.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from bookstore.conf import Settings
from bookstore.core import isbn as isbnlib
from bookstore.enrich import providers
from bookstore.enrich.providers import Lookup


def fake_client(web) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(web.handler), base_url="https://openlibrary.org")


@pytest.fixture
def make_lookup(web, shop_settings: Settings) -> Callable[..., Lookup]:
    """A Lookup whose every request FakeWeb answers, with settings changed as asked."""
    made: list[Lookup] = []

    def make(**overrides: Any) -> Lookup:
        found = Lookup(shop_settings.override(**overrides) if overrides else shop_settings, client=fake_client(web))
        made.append(found)
        return found

    yield make
    for found in made:
        found.close()
        found.client.close()


@pytest.fixture
def lookup(make_lookup) -> Lookup:
    return make_lookup()


@pytest.fixture
def fake_providers(monkeypatch, web):
    """Every Lookup the API or a command makes for itself asks FakeWeb."""
    monkeypatch.setattr(providers, "http_client", lambda settings: fake_client(web))
    return web


@pytest.fixture
def shop(settings) -> Callable[..., Settings]:
    """Change the running shop's settings (``settings.SHOP``) for one test: ``shop(offline=True)``."""

    def change(**changes: Any) -> Settings:
        settings.SHOP = settings.SHOP.override(**changes)
        return settings.SHOP

    return change


@pytest.fixture
def media(settings, tmp_path: Path) -> Path:
    """Uploaded files go to this test's own folder."""
    settings.MEDIA_ROOT = tmp_path / "media"
    return settings.MEDIA_ROOT


# -- a small Open Library, as dump files ----------------------------------------------------------
def isbn10(first9: str) -> str:
    return first9 + isbnlib.isbn10_check_digit(first9)


PENGUIN_MP = isbn10("014043016")
OXFORD_MP = isbn10("019250015")
MIDLAND = isbn10("025320022")
BOLLINGEN = isbn10("069101797")


def _line(kind: str, key: str, doc: dict) -> str:
    doc = {"key": key, "type": {"key": f"/type/{kind}"}, **doc}
    return f"/type/{kind}\t{key}\t1\t2026-01-01T00:00:00\t{json.dumps(doc)}\n"


def write_dumps(folder: Path) -> Path:
    authors = [
        ("/authors/OL1A", {"name": "Jane Austen", "birth_date": "1775", "death_date": "1817"}),
        ("/authors/OL2A", {"name": "Mark Van Doren"}),
        ("/authors/OL3A", {"name": "Johann Jakob Bachofen"}),
        ("/authors/OL4A", {"name": "Someone Else"}),
    ]
    works = [
        ("/works/OL10W", {"title": "Mansfield Park", "authors": [{"author": {"key": "/authors/OL1A"}}],
                          "subjects": ["Fiction", "England -- Fiction"], "covers": [-1, 555],
                          "description": {"type": "/type/text", "value": "Fanny Price grows up at Mansfield."}}),
        # a stray copy of the same work, as Open Library has many: one edition, no author
        ("/works/OL11W", {"title": "Mansfield Park"}),
        ("/works/OL12W", {"title": "John Dryden", "subtitle": "a study of his poetry",
                          "authors": [{"type": {"key": "/type/author_role"}, "author": {"key": "/authors/OL2A"}}]}),
        ("/works/OL13W", {"title": "Myth, religion, and mother right", "authors": [{"author": {"key": "/authors/OL3A"}}],
                          "description": "Selected writings."}),
        ("/works/OL14W", {"title": "Mother right in law", "authors": [{"author": {"key": "/authors/OL4A"}}]}),
    ]
    editions = [
        ("/books/OL100M", {"works": [{"key": "/works/OL10W"}], "title": "Mansfield Park", "publishers": ["Penguin Books"],
                           "publish_date": "1966", "physical_format": "Paperback", "number_of_pages": 464,
                           "isbn_10": [PENGUIN_MP], "series": ["Penguin English library"], "covers": [777]}),
        ("/books/OL101M", {"works": [{"key": "/works/OL10W"}], "title": "Mansfield Park", "publishers": ["Oxford University Press"],
                           "publish_date": "1970", "physical_format": "Hardcover", "isbn_10": [OXFORD_MP]}),
        ("/books/OL102M", {"works": [{"key": "/works/OL10W"}], "title": "Mansfield Park", "publishers": ["Penguin Classics"],
                           "publish_date": "May 1, 1996", "physical_format": "Paperback", "isbn_13": ["9780140434934"]}),
        ("/books/OL110M", {"works": [{"key": "/works/OL11W"}], "title": "Mansfield Park", "publish_date": "2012"}),
        ("/books/OL120M", {"works": [{"key": "/works/OL12W"}], "title": "John Dryden", "publishers": ["Indiana University Press"],
                           "publish_date": "1960", "physical_format": "paper", "series": ["Midland books ; MB 22"],
                           "isbn_10": [MIDLAND]}),
        ("/books/OL130M", {"works": [{"key": "/works/OL13W"}], "title": "Myth, religion, and mother right",
                           "publishers": ["Princeton University Press"], "publish_date": "1967", "isbn_10": [BOLLINGEN],
                           "series": ["Bollingen series ; 84"], "languages": [{"key": "/languages/eng"}]}),
        ("/books/OL140M", {"works": [{"key": "/works/OL14W"}], "title": "Mother right in law", "publish_date": "1999"}),
        "not json at all",
    ]
    folder.mkdir(parents=True, exist_ok=True)
    for kind, rows in (("authors", authors), ("works", works), ("editions", editions)):
        with gzip.open(folder / f"ol_dump_{kind}_2026-11-30.txt.gz", "wt", encoding="utf-8") as fh:
            for row in rows:
                if isinstance(row, str):
                    fh.write(f"/type/edition\t/books/OL999M\t1\t2026\t{row}\n")
                else:
                    fh.write(_line(kind[:-1], *row))
    return folder


@pytest.fixture(scope="session")
def mirror_file(tmp_path_factory) -> Path:
    """The small Open Library, built once for the session (the build needs no database)."""
    from bookstore.enrich.mirror import build

    root = tmp_path_factory.mktemp("ol")
    out = root / "openlibrary.sqlite"
    build(write_dumps(root / "dumps"), out, jobs=1, progress=lambda _: None)
    return out


# -- digitized inventory cards ---------------------------------------------------------------------
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def page(n: int, **card: Any) -> dict:
    base = {"author": None, "authors": [], "title": None, "publisher": None, "source": None, "source_as_written": None,
            "list_price": None, "list_price_cents": None, "binding": None, "binding_normalized": None, "section": None,
            "code": None, "discount": None, "discount_percent": None, "cost": None, "cost_cents": None,
            "received": [], "inventory": [], "struck_out": [], "other_text": []}
    return {"page": n, "status": "ok", "image": {"enhanced": f"pages/page-{n:04d}.png"},
            "card": {**base, **card}, "validation": {"confidence": 0.97, "flags": [], "notes": [], "repairs": []}}


AUSTEN = page(2379, author="Austen, Jane", authors=["Austen, Jane"], title="Mansfield Park", publisher="Penguin",
              source="Penguin", source_as_written="Penguin", list_price="3.50", list_price_cents=350, binding="paper",
              binding_normalized="paperback", section="Brit", discount="41%", discount_percent=41,
              received=[{"date": "3-84", "date_iso": "1984-03", "quantity": 2, "quantity_as_written": "2"}],
              inventory=[{"date": "9.84", "date_iso": "1984-09", "sold": None, "on_hand": 2}])
DRYDEN = page(3000, author="Van Doren, Mark", authors=["Van Doren, Mark"], title="JOHN DRYDEN: A STUDY OF HIS POETRY",
              publisher="Indiana", source="Daedalus", source_as_written="Daedalus", list_price="1.95", list_price_cents=195,
              binding="paper", binding_normalized="paperback", section="British / Poet", code="MB22",
              received=[{"date": "4-30-80", "date_iso": "1980-04-30", "quantity": 1, "quantity_as_written": "1"}])


def write_cards(root: Path) -> Path:
    (root / "json").mkdir(parents=True)
    (root / "pages").mkdir()
    for data in (AUSTEN, DRYDEN, {"page": 1500, "status": "blank", "card": None}):
        (root / "json" / f"page-{data['page']:04d}.json").write_text(json.dumps(data))
        (root / "pages" / f"page-{data['page']:04d}.png").write_bytes(PNG)
    return root


@pytest.fixture
def cards_dir(tmp_path: Path) -> Path:
    """Two digitized cards and a blank page, with their page images."""
    return write_cards(tmp_path / "digitized")
