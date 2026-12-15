"""``bookstore seed``: a made-up shop of public-domain classics, through the app's own services, offline, once."""

from __future__ import annotations

import io

import httpx
import pytest
from django.contrib.postgres.search import SearchQuery
from django.core.management import call_command
from django.core.management.base import CommandError

from bookstore.catalog import services as catalog
from bookstore.catalog.models import Book, Collection, Tag
from bookstore.core.management.commands.seed import CLASSICS, FIRST_EDITIONS
from bookstore.core.models import AuditEvent
from bookstore.inventory.models import Copy, Location
from bookstore.sales.models import Order, OrderLine, Payment, Refund


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Seeding never touches the network: any request fails the test."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("seed made a network request")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def seed(*args: str) -> str:
    out = io.StringIO()
    call_command("seed", *args, stdout=out, stderr=io.StringIO())
    return out.getvalue()


def test_seed_makes_a_working_shop():
    said = seed()
    assert said.startswith(f"Seeded {len(CLASSICS)} books")
    assert Book.objects.count() == len(CLASSICS) and not Book.objects.exclude(source="seed").exists()
    assert not Book.objects.filter(isbn13__isnull=False).exists()   # works, as the shop catalogues a book with no ISBN

    rare = Copy.objects.filter(first_edition=True)
    assert rare.count() == len(FIRST_EDITIONS) and all(c.location.path == "Rare Books/Locked Case" for c in rare)
    assert all(c.condition_notes and c.price_cents > 100_000 for c in rare)
    assert Location.objects.get(path="Rare Books/Locked Case").parent.path == "Rare Books"
    assert len(set(Copy.objects.values_list("condition", flat=True))) >= 4
    assert not Copy.objects.filter(price_cents__isnull=True).exists() and not Copy.objects.filter(cost_cents__isnull=True).exists()

    assert Order.objects.count() == 4 and set(Order.objects.values_list("channel", flat=True)) == {"store", "web", "ebay"}
    assert Payment.objects.count() == 4 and Refund.objects.count() == 1
    returned = OrderLine.objects.get(active=False)
    assert returned.returned_at and Copy.objects.get(id=returned.copy_id).status == "in_stock"
    assert Copy.objects.filter(status="sold").count() == 3

    staff = Collection.objects.get(name="Staff Picks")
    assert staff.books.count() >= 5
    assert set(Tag.objects.values_list("tag", flat=True)) == {"book club", "gift idea"}
    found = Book.objects.filter(search_vector=SearchQuery("austen", config=catalog.SEARCH_CONFIG)).values_list("title", flat=True)
    assert set(found) == {"Pride and Prejudice", "Emma"}
    assert AuditEvent.objects.filter(kind="copy.sold").count() == 4 and AuditEvent.objects.filter(kind="copy.returned").count() == 1


def test_seed_refuses_a_catalog_that_is_not_empty_and_force_adds_only_what_is_missing():
    seed("--books", "3")
    assert set(Book.objects.values_list("title", flat=True)) == {title for title, *_rest in CLASSICS[:3]}
    before = (Copy.objects.count(), Order.objects.count(), AuditEvent.objects.count())
    with pytest.raises(CommandError, match="not empty"):
        seed()
    assert Book.objects.count() == 3

    assert seed("--books", "3", "--force").startswith("Nothing to add")
    assert Book.objects.count() == 3 and (Copy.objects.count(), Order.objects.count(), AuditEvent.objects.count()) == before

    seed("--books", "5", "--force")
    assert Book.objects.count() == 5


def test_seed_checks_its_number():
    with pytest.raises(CommandError, match="between 1 and"):
        seed("--books", "0")
    with pytest.raises(CommandError, match="between 1 and"):
        seed("--books", str(len(CLASSICS) + 1))
    assert not Book.objects.exists()


def test_the_seed_books_are_out_of_copyright():
    """Published before 1930, and each author died before 1955 (checked when the list was written; the years
    are here so a new entry is checked too)."""
    assert all(year < 1930 for _title, _author, year, *_rest in CLASSICS)
    assert len({title for title, *_rest in CLASSICS}) == len(CLASSICS)
