"""Undoing a match: an accepted card goes back to review, detached from its book, and one volume of a set
that Open Library records as one work becomes a book of its own."""

from __future__ import annotations

import pytest

from bookstore import intake
from bookstore.intake import IntakeError
from bookstore.models import Observation


def card(conn, settings, lookup, title: str, authors: list[str]) -> int:
    scan_id, _ = intake.record(conn, Observation(source="card", source_ref=title, title=title, authors=authors, published_by=1984))
    intake.process(conn, settings, lookup, scan_id)
    return scan_id


def test_a_wrong_match_goes_back_to_review_and_its_book_with_it(conn, settings, lookup, library):
    wrong = card(conn, settings, lookup, "MANSFIELD PARK", ["Austen, Jane"])
    book = intake.get_scan(conn, wrong)["book_id"]
    assert intake.get_scan(conn, wrong)["status"] == "accepted"
    again = intake.reopen(conn, wrong, note="audit: the card is another book")
    assert (again["status"], again["book_id"], again["deleted_book"], again["note"]) == ("review", None, book, "audit: the card is another book")
    assert conn.execute("SELECT COUNT(*) FROM books WHERE id = ?", (book,)).fetchone()[0] == 0   # nothing else was on it
    assert conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'scan.reopened'").fetchone()[0] == 1
    with pytest.raises(IntakeError):
        intake.reopen(conn, wrong)                                         # in review already


def test_a_shared_book_stays_and_a_volume_becomes_a_book_of_its_own(conn, settings, lookup, library):
    first = card(conn, settings, lookup, "MANSFIELD PARK", ["Austen, Jane"])
    second = card(conn, settings, lookup, "MANSFIELD PARK vol. II", ["Austen, Jane"])
    book = intake.get_scan(conn, first)["book_id"]
    assert intake.get_scan(conn, second)["book_id"] == book                # one work, so one book: the volumes merged
    assert intake.reopen(conn, second)["deleted_book"] is None             # the first card is still on it
    volume = intake.accept(conn, second, candidate=0, separate=True, title="Mansfield Park, Volume II")
    other = volume["book_id"]
    assert other != book
    rows = conn.execute("SELECT title, work_key FROM books WHERE id IN (?, ?) ORDER BY id", (book, other)).fetchall()
    assert [r["title"] for r in rows] == ["Mansfield Park", "Mansfield Park, Volume II"] and rows[0]["work_key"] == rows[1]["work_key"]
    third = card(conn, settings, lookup, "MANSFIELD PARK vol. 2", ["Austen, Jane"])
    intake.reopen(conn, third)
    assert intake.accept(conn, third, candidate=0, separate=True, title="Mansfield Park, Volume II")["book_id"] == other   # same volume
