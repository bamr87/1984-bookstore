"""The intake and enrichment commands (``bookstore add``, ``scan``, ``process``, ``import``, ``review``,
``enrich``, ``mirror``, ``covers``), run as Django management commands."""

from __future__ import annotations

import io
import json
import sys

import pytest
from django.core.management import CommandError, call_command

from bookstore.catalog import services as catalog
from bookstore.core.records import Observation
from bookstore.enrich import editions
from bookstore.intake import services as intake
from bookstore.intake.models import Scan

from .conftest import LEGACY
from .fixtures_intake import AUSTEN, DRYDEN, PENGUIN_MP, fake_providers, mirror_file, shop, write_dumps  # noqa: F401


def run(capsys, *args: str) -> str:
    """A command's output; a command that fails raises CommandError, its message on standard error."""
    capsys.readouterr()
    call_command(*args)
    return capsys.readouterr().out


def fails(capsys, *args: str) -> str:
    capsys.readouterr()
    with pytest.raises(CommandError):
        call_command(*args)
    return capsys.readouterr().err


def test_catalog_and_stock_offline(capsys):
    added = run(capsys, "add", "--title", "Jacob's Room", "-a", "Woolf, Virginia", "--offline")
    assert "[pending]" in added and "offline" in added           # matched when next online; a person may decide now
    scan_id = Scan.objects.get().id
    accepted = run(capsys, "review", "accept", str(scan_id), "--receive", "2")
    book_id = intake.get_scan(scan_id)["book_id"]
    assert f"scan {scan_id} accepted -> book {book_id}" in accepted
    book = catalog.get_book(book_id)
    assert book["title"] == "Jacob's Room" and book["authors"] == ["Virginia Woolf"] and book["stock"]["in_stock"] == 2
    assert "error: scan" in fails(capsys, "review", "accept", str(scan_id))                 # already accepted: a clean error
    assert f"error: no scan {10**9}" in fails(capsys, "review", "reject", str(10**9))
    assert "error: not a valid ISBN: 123" in fails(capsys, "add", "123")
    assert "error: give an ISBN or --title" in fails(capsys, "add")


def test_add_by_isbn_looks_it_up(capsys, fake_providers, library):  # noqa: F811
    out = run(capsys, "add", "9780141439808", "--receive", "1", "--price", "3.50", "--json")
    scan = json.loads(out)
    assert scan["status"] == "accepted" and catalog.get_book(scan["book_id"])["stock"]["in_stock"] == 1
    assert "error: price" in fails(capsys, "add", "9780141439808", "--price", "lots")


def test_scanner_reads_stdin(capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("9780141439809\n9780141439808\n"))
    result = run(capsys, "scan", "--receive", "1", "--offline")
    scan_id = Scan.objects.get().id
    assert "not an ISBN" in result
    assert f"scan {scan_id} [pending] 9780141439808" in result   # offline: waits to be matched online


def test_the_scanner_does_not_wait_for_a_person_under_ci(capsys, monkeypatch):
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Terminal("9780141439808\n"))
    monkeypatch.setenv("CI", "true")
    assert "no one to scan for here" in fails(capsys, "scan", "--offline")
    assert not Scan.objects.exists()


def test_legacy_import(capsys):
    result = run(capsys, "import", "legacy", str(LEGACY / "verified_output.csv"))
    assert "recorded 3508 new scan(s)" in result
    again = run(capsys, "import", "legacy", str(LEGACY / "verified_output.csv"))
    assert "0 new" in again and "3508 already known" in again


def test_csv_import_and_processing(capsys, tmp_path, fake_providers, library):  # noqa: F811
    path = tmp_path / "stock.csv"
    path.write_text("Book Name,Writer,ISBN,Qty,Shelf\nMansfield Park,Jane Austen,9780141439808,2,Fiction\nBad,X,123,,\n")
    out = run(capsys, "import", "csv", str(path), "--map", "Book Name=title", "--receive", "--process")
    assert "recorded 1 new scan(s); 0 already known; 1 error(s)" in out and "1 accepted" in out
    book = catalog.get_book(Scan.objects.get().book_id)
    assert book["stock"]["in_stock"] == 2
    assert "unknown fields: titel" in fails(capsys, "import", "csv", str(path), "--map", "Book Name=titel")
    assert "error: no file" in fails(capsys, "import", "csv", str(tmp_path / "nowhere.csv"))


def test_review_commands(capsys, fake_providers, library):  # noqa: F811
    for title in ("Persuasion", "Smudge"):
        intake.record(Observation(source="test", title=title))
    run(capsys, "process")
    persuasion, smudge = Scan.objects.order_by("id")
    listed = run(capsys, "review", "list")
    assert "SCAN" in listed and "2 in review · 0 pending · 0 accepted · 0 rejected" in listed
    assert json.loads(run(capsys, "review", "list", "--json"))[0]["id"] == persuasion.id
    shown = run(capsys, "review", "show", str(smudge.id))
    assert f"scan {smudge.id} [review] Smudge" in shown and "no candidates found" in shown
    assert "scan(s) would be accepted" in run(capsys, "review", "bulk", "--min", "0.9")
    assert f"scan {smudge.id} rejected" in run(capsys, "review", "reject", str(smudge.id), "--note", "not a book")
    library.work("Smudge", ["A. Smudger"], "/works/OL77W")
    retried = run(capsys, "review", "retry", str(smudge.id))
    assert f"scan {smudge.id} [review] Smudge" in retried and "[0]" in retried
    run(capsys, "review", "accept", str(persuasion.id), "--title", "Persuasion", "-a", "Jane Austen")
    reopened = run(capsys, "review", "reopen", str(persuasion.id), "--note", "the wrong book")
    assert f"scan {persuasion.id}: back in review; book" in reopened and "removed (nothing else on it)" in reopened
    assert "AI is off" in fails(capsys, "review", "rematch")


def test_mirror_cards_and_enrich_commands(capsys, tmp_path, shop):  # noqa: F811
    dumps = write_dumps(tmp_path / "dumps")
    built = run(capsys, "mirror", "build", str(dumps), "--out", str(tmp_path / "ol.sqlite"), "--jobs", "1")
    assert "BOOKSTORE_OPENLIBRARY_MIRROR=" in built
    assert "no mirror: set BOOKSTORE_OPENLIBRARY_MIRROR" in fails(capsys, "mirror", "info")
    assert "enrich needs the Open Library mirror" in fails(capsys, "enrich")
    shop(openlibrary_mirror=tmp_path / "ol.sqlite")

    assert "2026-11-30" in run(capsys, "mirror", "info")
    assert json.loads(run(capsys, "mirror", "info", "--json"))["works"] == "5"
    assert "OL10W" in run(capsys, "mirror", "search", "mansfield park", "--author", "Austen, Jane")
    assert "Penguin Books" in run(capsys, "mirror", "isbn", PENGUIN_MP)
    assert "has no edition with ISBN" in fails(capsys, "mirror", "isbn", "9780000000002")

    cards = tmp_path / "cards" / "json"
    cards.mkdir(parents=True)
    for data in (AUSTEN, DRYDEN, {"page": 1500, "status": "blank", "card": None}):
        (cards / f"page-{data['page']:04d}.json").write_text(json.dumps(data))
    imported = run(capsys, "import", "cards", str(tmp_path / "cards"), "--process", "--offline")
    assert "recorded 2 new scan(s)" in imported and "1 blank page(s) skipped" in imported and "2 accepted" in imported
    assert "2 with a probable edition, 2 of them with its ISBN" in run(capsys, "enrich", "--cards-only")
    austen = Scan.objects.get(source_ref="page-2379").book_id
    top = editions.editions_of(austen)[0]
    assert top["probable"] and top["isbn13"] == "9780140430165"


def test_review_verdicts_command(capsys, tmp_path, shop, mirror_file):  # noqa: F811
    shop(openlibrary_mirror=mirror_file)
    scan_id, _ = intake.record(Observation(source="card", source_ref="x", title="MYTH RELIG & MOTHER RT", authors=["Bachofen, JJ"], published_by=1984))
    Scan.objects.filter(id=scan_id).update(status="review", candidates=[])
    answers = tmp_path / "answers.jsonl"
    answers.write_text(json.dumps({"scan": scan_id, "decision": "match", "work": "OL13W", "confidence": "high", "reason": "Bachofen"}) + "\n")
    dry = run(capsys, "review", "verdicts", str(answers), "--reviewer", "reviewer-x")
    assert "1 accepted" in dry and "dry run" in dry and intake.get_scan(scan_id)["status"] == "review"
    done = json.loads(run(capsys, "review", "verdicts", str(answers), "--reviewer", "reviewer-x", "--apply", "--json"))
    assert done["accepted"] == 1 and intake.get_scan(scan_id)["resolution"] == "reviewer"
    answers.write_text("{not json\n")
    assert "line 1 is not JSON" in fails(capsys, "review", "verdicts", str(answers), "--reviewer", "reviewer-x")


def test_covers_fetch_needs_the_network(capsys, shop, tmp_path):  # noqa: F811
    shop(offline=True)
    assert "not while offline" in fails(capsys, "covers", "fetch", str(tmp_path / "covers"))


def test_a_condition_is_checked_before_anything_is_recorded(capsys):
    assert "condition must be one of" in fails(capsys, "add", "--title", "Emma", "--condition", "mint", "--offline")
    assert not Scan.objects.exists()
