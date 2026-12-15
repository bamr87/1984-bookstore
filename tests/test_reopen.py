"""Undoing a match: an accepted card goes back to review, detached from its book, and one volume of a set
that Open Library records as one work becomes a book of its own."""

from __future__ import annotations

import pytest

from bookstore.catalog.models import Book
from bookstore.core.models import AuditEvent
from bookstore.core.records import Observation
from bookstore.intake import services as intake
from bookstore.intake.services import IntakeError
from bookstore.inventory import services as inventory
from tests.fixtures_intake import lookup, make_lookup  # noqa: F401


def card(settings, lookup, title: str, authors: list[str]) -> int:  # noqa: F811
    scan_id, _ = intake.record(Observation(source="card", source_ref=title, title=title, authors=authors, published_by=1984))
    intake.process(settings, lookup, scan_id)
    return scan_id


def test_a_wrong_match_goes_back_to_review_and_its_book_with_it(shop_settings, lookup, library):  # noqa: F811
    wrong = card(shop_settings, lookup, "MANSFIELD PARK", ["Austen, Jane"])
    book = intake.get_scan(wrong)["book_id"]
    assert intake.get_scan(wrong)["status"] == "accepted"
    again = intake.reopen(wrong, note="audit: the card is another book")
    assert (again["status"], again["book_id"], again["deleted_book"], again["note"]) == ("review", None, book, "audit: the card is another book")
    assert not Book.objects.filter(id=book).exists()                        # nothing else was on it
    assert AuditEvent.objects.filter(kind="scan.reopened").count() == 1
    with pytest.raises(IntakeError, match="not accepted: nothing to reopen"):
        intake.reopen(wrong)                                                # in review already


def test_a_shared_book_stays_and_a_volume_becomes_a_book_of_its_own(shop_settings, lookup, library):  # noqa: F811
    first = card(shop_settings, lookup, "MANSFIELD PARK", ["Austen, Jane"])
    second = card(shop_settings, lookup, "MANSFIELD PARK vol. II", ["Austen, Jane"])
    book = intake.get_scan(first)["book_id"]
    assert intake.get_scan(second)["book_id"] == book                       # one work, so one book: the volumes merged
    assert intake.reopen(second)["deleted_book"] is None                    # the first card is still on it
    volume = intake.accept(second, candidate=0, separate=True, title="Mansfield Park, Volume II")
    other = volume["book_id"]
    assert other != book
    rows = list(Book.objects.filter(id__in=(book, other)).order_by("id").values("title", "work_key"))
    assert [r["title"] for r in rows] == ["Mansfield Park", "Mansfield Park, Volume II"] and rows[0]["work_key"] == rows[1]["work_key"]
    third = card(shop_settings, lookup, "MANSFIELD PARK vol. 2", ["Austen, Jane"])
    intake.reopen(third)
    assert intake.accept(third, candidate=0, separate=True, title="Mansfield Park, Volume II")["book_id"] == other   # same volume


def test_a_book_with_stock_stays_when_its_card_is_reopened(shop_settings, lookup, library):  # noqa: F811
    scan = card(shop_settings, lookup, "MANSFIELD PARK", ["Austen, Jane"])
    book = intake.get_scan(scan)["book_id"]
    inventory.receive(book)
    assert intake.reopen(scan)["deleted_book"] is None and Book.objects.filter(id=book).exists()
