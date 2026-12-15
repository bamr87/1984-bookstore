"""Digitized inventory cards end to end: imported, matched against the Open Library mirror, their
editions ranked from the card's evidence, and shown through the API with the card's image."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from django.core.management import call_command

from bookstore.catalog.models import Book, BookEdition
from bookstore.core import isbn as isbnlib
from bookstore.core.models import AuditEvent
from bookstore.core.records import Observation
from bookstore.enrich import editions
from bookstore.intake import services as intake
from bookstore.intake.models import Scan, ScanRematch
from bookstore.scan.cards import cards_of_book, iter_folder, observation
from tests.fixtures_intake import (  # noqa: F401
    MIDLAND,
    OXFORD_MP,
    PENGUIN_MP,
    PNG,
    cards_dir,
    make_lookup,
    mirror_file,
    shop,
)


@pytest.fixture()
def loaded(shop_settings, make_lookup, mirror_file, cards_dir):  # noqa: F811
    """The two cards imported, matched against the mirror and enriched."""
    lookup = make_lookup(openlibrary_mirror=mirror_file)
    for _, obs in iter_folder(cards_dir):
        if obs is not None:
            intake.record(obs)
    tally = intake.process_pending(shop_settings.override(openlibrary_mirror=mirror_file), lookup)
    editions.enrich_all(lookup.mirror, only_cards=True)
    return lookup, tally


def book_of(source_ref: str) -> int:
    return Scan.objects.get(source_ref=source_ref).book_id


def test_card_page_maps_onto_an_observation(cards_dir: Path):  # noqa: F811
    found = {p.stem: o for p, o in iter_folder(cards_dir)}
    assert found["page-1500"] is None                         # a blank page is skipped, not an error
    obs = found["page-2379"]
    assert (obs.source, obs.source_ref, obs.title, obs.authors) == ("card", "page-2379", "Mansfield Park", ["Austen, Jane"])
    assert (obs.publisher, obs.binding, obs.section, obs.price_cents, obs.quantity, obs.receive) == ("Penguin", "paperback", "Brit", 350, 2, 0)
    assert "received 3-84 × 2" in obs.notes and "count 9.84: on hand 2" in obs.notes and "discount 41%" in obs.notes
    assert obs.raw["card"]["inventory"][0]["on_hand"] == 2 and obs.raw["image"] == "pages/page-2379.png"
    assert observation({"page": 7, "card": {"title": None, "authors": []}}) is None


def test_cards_match_from_the_mirror_and_editions_rank_on_the_card(loaded, web):
    _, tally = loaded
    assert tally["accepted"] == 2 and web.calls == []
    austen = book_of("page-2379")
    ranked = editions.editions_of(austen)
    top = ranked[0]
    assert top["isbn13"] == isbnlib.to_isbn13(PENGUIN_MP) and top["probable"] and not top["confirmed"]
    assert any("Penguin" in e for e in top["evidence"]) and any("before the shop received it in 1984" in e for e in top["evidence"])
    # the Penguin Classics printing of 1996, after the card's 1984, is not ranked at all
    assert ranked and all(e["published_year"] is None or e["published_year"] <= 1984 for e in ranked)
    book = Book.objects.get(id=austen)
    assert book.isbn13 is None                                 # probable is not certain
    assert book.description == "Fanny Price grows up at Mansfield." and book.publisher == "Penguin Books"
    assert AuditEvent.objects.filter(kind="book.enriched", book_id=austen).exists()

    dryden = book_of("page-3000")
    top = editions.editions_of(dryden)[0]
    assert top["isbn13"] == isbnlib.to_isbn13(MIDLAND) and top["probable"]
    assert any("code MB22 is in its series" in e for e in top["evidence"])
    cards = cards_of_book(dryden)
    assert [c["page"] for c in cards] == [3000] and cards[0]["image"] == f"/api/v1/scans/{cards[0]['scan_id']}/image"
    assert editions.cards_for_book(dryden)[0]["code"] == "MB22"


@pytest.mark.skip(reason="waits on the search port: bookstore.catalog.search is a contract stub in this worktree")
def test_search_finds_a_book_by_a_probable_editions_isbn(loaded):
    from bookstore.catalog import search

    found = search.search(search.parse(PENGUIN_MP))           # a bare ISBN is read as isbn:
    assert [b["title"] for b in found["items"]] == ["Mansfield Park"]


@pytest.fixture()
def client(api, shop, loaded, mirror_file, cards_dir):  # noqa: F811
    shop(openlibrary_mirror=mirror_file, card_images=cards_dir)
    return api


def test_book_api_shows_card_editions_and_image(client):
    austen = book_of("page-2379")
    book = client.get(f"/api/v1/books/{austen}").json()
    assert book["editions"][0]["probable"] and book["editions"][0]["edition_id"] == "OL100M"
    card = book["cards"][0]
    assert card["page"] == 2379 and card["card"]["section"] == "Brit" and card["card"]["inventory"][0]["on_hand"] == 2
    image = client.get(card["image"])
    assert image.status_code == 200 and image["content-type"] == "image/png" and b"".join(image.streaming_content) == PNG
    assert image["cache-control"] == "private, max-age=86400"
    assert "brit" in book["tags"] and "Inventory cards 1978-1984" in book["collections"]


@pytest.mark.skip(reason="waits on the search port: /api/v1/search is a contract stub in this worktree")
def test_book_api_search_finds_a_probable_editions_isbn(client):
    austen = book_of("page-2379")
    assert client.get("/api/v1/search", {"q": f"isbn:{PENGUIN_MP}"}).json()["items"][0]["id"] == str(austen)


def test_card_image_stays_inside_the_card_folder(client):
    scan = Scan.objects.get(source_ref="page-2379")
    scan.raw = {**scan.raw, "image": "../../etc/passwd"}
    scan.save(update_fields=["raw"])
    assert client.get(f"/api/v1/scans/{scan.id}/image").status_code == 404


def test_card_image_needs_the_card_folder(api, loaded):
    scan = Scan.objects.get(source_ref="page-2379")
    missing = api.get(f"/api/v1/scans/{scan.id}/image")
    assert missing.status_code == 404 and missing.json()["error"]["message"] == f"scan {scan.id} has no image here"


def test_confirming_an_edition_makes_it_the_books_isbn(client, loaded):
    lookup, _ = loaded
    austen = book_of("page-2379")
    book = client.post(f"/api/v1/books/{austen}/editions/OL100M/confirm").json()
    assert book["isbn13"] == isbnlib.to_isbn13(PENGUIN_MP) and book["verified"]
    assert [e["confirmed"] for e in book["editions"]][0] is True
    assert AuditEvent.objects.filter(kind="book.edition_confirmed", book_id=austen).exists()
    assert client.post(f"/api/v1/books/{austen}/editions/OL999M/confirm").status_code in (404, 409, 422)
    bad = client.post(f"/api/v1/books/{austen}/editions/OL1W/confirm")
    assert bad.status_code == 422 and bad.json()["error"]["message"] == "an edition id looks like OL123M"
    assert client.post("/api/v1/books/999999999/editions/OL100M/confirm").status_code == 404
    editions.enrich_book(lookup.mirror, austen)               # re-ranking keeps what a person confirmed
    assert any(e["confirmed"] for e in editions.editions_of(austen))
    assert BookEdition.objects.filter(book_id=austen, confirmed=True).count() == 1


@pytest.mark.skip(reason="waits on the search port: /api/v1/browse is a contract stub in this worktree")
def test_browse_lists_sections_and_collections(client):
    facets = client.get("/api/v1/browse").json()
    sections = {f["value"]: f["books"] for f in facets["sections"]}
    assert sections["brit"] == 1 and sections["poet"] == 1
    assert {"value": "Inventory cards 1978-1984", "books": 2} in facets["collections"]
    assert any(d["value"] == 1960 for d in facets["decades"])


def test_publisher_shorthand_prefixes_and_imprints():
    pm = editions.publisher_match
    assert pm("HBJ", ["Harcourt Brace Jovanovich"]) == 1.0
    assert pm("Cal", ["University of California Press"]) == 1.0                 # a typist's abbreviation
    assert pm("U. of Chicago", ["University of Chicago Press"]) == 1.0
    assert pm("Avon Bard", ["Avon Books"]) >= 0.85                                # the house, with an imprint
    assert pm("Penguin", ["Oxford University Press"]) < 0.5


def test_a_printing_recorded_twice_folds_and_recent_printings_break_ties():
    from bookstore.enrich.mirror import Edition

    def ed(n, year, isbn=None, pub="Crown Publishers"):
        return Edition(key=f"openlibrary:/books/OL{n}M", work_key=None, title="T", subtitle=None, publishers=[pub], publish_date=str(year),
                       year=year, physical_format=None, pages=None, isbn13=isbn, isbn10=None, cover_url=None, language=None,
                       series=None, lc_class=None, dewey=None, isbns=[isbn] if isbn else [])

    class Fake:
        def __init__(self, eds):
            self.eds = eds

        def editions(self, key):
            return self.eds

    ev = editions.CardEvidence(publisher="Crown", binding="hardcover", received_year=1978)
    # the 1971 printing twice (once without its ISBN) and an older one: the duplicate folds, and the
    # nearer printing leads, though not by enough to be called probable
    ranked = editions.rank_editions(Fake([ed(1, 1971), ed(2, 1971, "9780517000014"), ed(3, 1948)]), "w", ev)
    assert [m.edition.key.rsplit("/", 1)[-1] for m in ranked] == ["OL2M", "OL3M"]
    assert not ranked[0].probable
    ranked = editions.rank_editions(Fake([ed(2, 1971, "9780517000014"), ed(4, 1990, "9780517000021")]), "w", ev)
    assert ranked[0].edition.year == 1971 and ranked[0].probable                  # 1990 is after the card: not it


def test_printed_evidence_from_inside_the_book_ranks_its_edition(shop_settings, make_lookup, mirror_file, monkeypatch):  # noqa: F811
    """A book in hand today, not on a card: the ISBN printed on its copyright page (the library's scanned text)
    picks its edition, and the page naming the publisher backs it."""
    from bookstore.library import services as library

    lookup = make_lookup(openlibrary_mirror=mirror_file)
    scan = intake.ingest(shop_settings.override(openlibrary_mirror=mirror_file), lookup,
                         Observation(source="web", title="Mansfield Park", authors=["Jane Austen"]))
    oxford = isbnlib.to_isbn13(OXFORD_MP)
    monkeypatch.setattr(library, "evidence", lambda book_id: ({oxford}, "Oxford University Press, Walton Street, Oxford"))
    changed = editions.enrich_book(lookup.mirror, scan["book_id"])
    top = editions.editions_of(scan["book_id"])[0]
    assert changed["probable_isbn"] == oxford and top["probable"] and f"ISBN {oxford} is printed in the copy" in top["evidence"]
    assert Book.objects.get(id=scan["book_id"]).isbn13 is None              # still only probable


def test_an_outside_reviewers_verdicts_on_the_review_queue(make_lookup, mirror_file, shop, capsys):  # noqa: F811
    """The cards in review go out as a sheet; the verdicts come back and are applied on the same terms as the
    matcher's: a match is accepted only if the work exists and was in print by the card's date."""
    from bookstore.intake.rematch import apply_verdicts, review_sheet

    lookup = make_lookup(openlibrary_mirror=mirror_file)
    ids = {}
    for title, authors in (("MYTH RELIG & MOTHER RT", ["Bachofen, JJ"]), ("MANSFIELD PK", ["?"]), ("A LOST BOOK", ["Nobody"]), ("SMUDGE", [])):
        scan_id, _ = intake.record(Observation(source="card", source_ref=title, title=title, authors=authors, published_by=1984))
        Scan.objects.filter(id=scan_id).update(status="review", candidates=[])
        ids[title] = scan_id
    sheet = review_sheet(lookup.mirror)
    assert [card["scan"] for card in sheet] == list(ids.values())
    assert "OL13W" in [c["work"] for c in sheet[0]["candidates"]]          # found by searching the card's words

    verdicts = [
        {"scan": ids["MYTH RELIG & MOTHER RT"], "decision": "match", "work": "OL13W", "confidence": "high", "reason": "Bachofen's essays", "book": "Myth, Religion, and Mother Right"},
        {"scan": ids["MANSFIELD PK"], "decision": "match", "work": "OL11W", "confidence": "high", "reason": "the stray record", "book": "Mansfield Park"},
        {"scan": ids["A LOST BOOK"], "decision": "match", "work": "OL999W", "confidence": "high", "reason": "made up", "book": "?"},
        {"scan": ids["SMUDGE"], "decision": "unsure", "work": None, "confidence": "low", "reason": "unreadable", "book": "?"},
    ]
    dry = apply_verdicts(lookup.mirror, verdicts, reviewer="reviewer-x", apply=False)
    assert (dry["accepted"], dry["suggested"], dry["unsure"], dry["unknown work"]) == (1, 1, 1, 1)
    assert ScanRematch.objects.count() == 0                                # a dry run writes nothing
    done = apply_verdicts(lookup.mirror, verdicts, reviewer="reviewer-x")
    assert any("OL11W has no edition by 1984" in p for p in done["problems"]) and any("OL999W" in p for p in done["problems"])
    accepted = intake.get_scan(ids["MYTH RELIG & MOTHER RT"])
    assert (accepted["status"], accepted["resolution"]) == ("accepted", "reviewer")
    later = intake.get_scan(ids["MANSFIELD PK"])
    assert later["status"] == "review" and later["note"].startswith("reviewer-x: #1 Mansfield Park") and later["candidates"][0]["work_key"].endswith("OL11W")
    assert intake.get_scan(ids["SMUDGE"])["note"] == "reviewer-x: unsure — unreadable Reads as: ?."
    kept = list(ScanRematch.objects.order_by("scan_id").values_list("decision", flat=True))
    assert kept == ["accepted", "suggested", "none"]

    # the command line: the sheet is every card still in review, one JSON line each
    shop(openlibrary_mirror=mirror_file)
    capsys.readouterr()
    call_command("review", "sheet")
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [line["scan"] for line in lines] == [ids["MANSFIELD PK"], ids["A LOST BOOK"], ids["SMUDGE"]]


def test_verdicts_are_checked_before_any_is_applied(make_lookup, mirror_file):  # noqa: F811
    from bookstore.intake.rematch import apply_verdicts

    lookup = make_lookup(openlibrary_mirror=mirror_file)
    scan_id, _ = intake.record(Observation(source="card", source_ref="x", title="MYTH RELIGION", authors=["Bachofen, JJ"], published_by=1984))
    Scan.objects.filter(id=scan_id).update(status="review", candidates=[])
    good = {"scan": scan_id, "decision": "match", "work": "OL13W", "confidence": "high", "reason": "it is"}
    for bad, message in (({"decision": "match"}, "verdict 2 names no scan"), ({"scan": scan_id, "decision": "Match"}, "decision must be one of"),
                         ({"scan": 10**9, "decision": "none"}, f"no scan {10**9}")):
        with pytest.raises(intake.IntakeError, match=message):
            apply_verdicts(lookup.mirror, [good, bad], reviewer="reviewer-x")
    with pytest.raises(intake.IntakeError, match="resolution must be 1 to 40"):
        apply_verdicts(lookup.mirror, [good], reviewer="reviewer-x", resolution="x" * 41)
    assert intake.get_scan(scan_id)["status"] == "review" and not ScanRematch.objects.exists()   # nothing half-done


def test_a_reviewer_can_give_a_volume_a_book_of_its_own(make_lookup, mirror_file):  # noqa: F811
    from bookstore.intake.rematch import apply_verdicts

    lookup = make_lookup(openlibrary_mirror=mirror_file)
    ids = []
    for title in ("MYTH RELIGION & MOTHER RIGHT I", "MYTH RELIGION & MOTHER RIGHT II"):
        scan_id, _ = intake.record(Observation(source="card", source_ref=title, title=title, authors=["Bachofen, JJ"], published_by=1984))
        Scan.objects.filter(id=scan_id).update(status="review", candidates=[])
        ids.append(scan_id)
    verdicts = [{"scan": ids[0], "decision": "match", "work": "OL13W", "confidence": "high", "reason": "volume I"},
                {"scan": ids[1], "decision": "match", "work": "OL13W", "confidence": "high", "reason": "volume II, recorded with the set",
                 "separate": True, "title": "Myth, Religion, and Mother Right, Volume II"}]
    assert apply_verdicts(lookup.mirror, verdicts, reviewer="reviewer-x")["accepted"] == 2
    books = [intake.get_scan(i)["book_id"] for i in ids]
    assert books[0] != books[1]
    titles = list(Book.objects.filter(id__in=books).order_by("id").values_list("title", flat=True))
    assert titles == ["Myth, religion, and mother right", "Myth, Religion, and Mother Right, Volume II"]


def test_rerank_uses_the_mirror_when_the_shop_has_one(shop_settings, make_lookup, mirror_file, tmp_path):  # noqa: F811
    from bookstore.core.errors import Unavailable

    scan = intake.ingest(shop_settings.override(openlibrary_mirror=mirror_file), make_lookup(openlibrary_mirror=mirror_file),
                         Observation(source="web", title="Mansfield Park", authors=["Jane Austen"]))
    assert editions.rerank(scan["book_id"], shop_settings) is None                          # no mirror: nothing to rank against
    changed = editions.rerank(scan["book_id"], shop_settings.override(openlibrary_mirror=mirror_file))
    assert changed["book_id"] == scan["book_id"] and Book.objects.get(id=scan["book_id"]).description
    with pytest.raises(Unavailable):
        editions.rerank(scan["book_id"], shop_settings.override(openlibrary_mirror=tmp_path / "nowhere.sqlite"))
