"""Fixtures for search, browse, analytics, exports and the staff app: a small catalog to find things in.
Test modules take them with ``from .fixtures_search import *``."""

from __future__ import annotations

from typing import Any

import pytest
from django.utils import timezone

from bookstore.catalog import organize, search
from bookstore.catalog import services as catalog
from bookstore.market.models import BookRarity, BookValue

__all__ = ["shop", "shelf", "value", "rarity", "listed", "titles"]


def value(book_id: int, cents: int, basis: str = "edition", *, base_cents: int = 0, confidence: str = "medium") -> None:
    """A book's estimated value, as the market port writes it."""
    BookValue.objects.create(book_id=book_id, value_cents=cents, low_cents=cents, high_cents=cents, currency="USD", basis=basis,
                             confidence=confidence, points=1, offers=1, explanation="test", base_cents=base_cents, computed_at=timezone.now())


def rarity(book_id: int, score: int, level: str | None) -> None:
    BookRarity.objects.create(book_id=book_id, score=score, level=level, signals=[{"points": score, "text": "a test sign"}])


def listed(text: str = "", **options: Any) -> dict[str, Any]:
    """``search.search`` with filters, a sort, a grouping and a page, as the API passes them."""
    page = ("sort", "order", "group", "limit", "offset")
    query = search.parse(text, **{k: v for k, v in options.items() if k not in page})
    for key in page:
        if key in options:
            setattr(query, key, options[key])
    return search.search(query)


def titles(result: dict[str, Any]) -> list[str]:
    return [i["title"] for i in result["items"]]


@pytest.fixture
def shop() -> dict[str, int]:
    """Three books: Austen with an ISBN, Woolf from the Hogarth Press, Eliot's essays."""
    emma = catalog.add_book(title="Emma", authors=["Austen, Jane"], isbn="0141439580", published_year=1815, subjects=["Fiction", "Love stories"])
    waves = catalog.add_book(title="The Waves", authors=["Virginia Woolf"], published_year=1931, subjects=["Fiction", "Modernism"],
                             publisher="Hogarth Press")
    eliot = catalog.add_book(title="Selected Essays", authors=["T. S. Eliot"], published_year=1932,
                             subjects=["Literature, criticism", "History and criticism"])
    return {"emma": emma, "waves": waves, "eliot": eliot}


@pytest.fixture
def shelf() -> dict[str, int]:
    """Five books: two sections, a co-authored book, a book with no year, one with no binding, values
    from the market and one borrowed from similar books."""
    books = {
        "emma": catalog.add_book(title="Emma", authors=["Jane Austen"], publisher="Penguin", published_year=1815,
                                 binding="paperback", cover_url="https://covers.openlibrary.org/b/id/1-M.jpg", subjects=["Courtship"]),
        "persuasion": catalog.add_book(title="Persuasion", authors=["Jane Austen"], publisher="Penguin", published_year=1817,
                                       binding="hardcover", subjects=["Courtship"]),
        "omens": catalog.add_book(title="Good Omens", authors=["Terry Pratchett", "Neil Gaiman"], publisher="Gollancz",
                                  published_year=1990, binding="paperback"),
        "beowulf": catalog.add_book(title="Beowulf", publisher="Faber", binding="paperback"),
        "atlas": catalog.add_book(title="The Atlas", authors=["A. Cartographer"], published_year=1972),
    }
    organize.tag(books["emma"], "brit")
    organize.tag(books["persuasion"], "brit", "classic")
    organize.tag(books["omens"], "fantasy")
    value(books["emma"], 650)
    value(books["persuasion"], 2400)
    value(books["omens"], 1200, basis="work")
    value(books["beowulf"], 700, basis="similar")   # a placeholder, not a market value
    return books
