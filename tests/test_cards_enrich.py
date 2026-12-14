"""Digitized inventory cards end to end: imported, matched against the Open Library mirror, their
editions ranked from the card's evidence, and shown through the API with the card's image."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bookstore import intake
from bookstore import isbn as isbnlib
from bookstore.api import create_app
from bookstore.enrich import editions
from bookstore.enrich.mirror import build
from bookstore.scan.cards import iter_folder, observation

from .test_mirror import MIDLAND, PENGUIN_MP, write_dumps

PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def page(n: int, **card) -> dict:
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


@pytest.fixture(scope="module")
def mirror_file(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("ol")
    build(write_dumps(root / "dumps"), root / "ol.sqlite", jobs=1, progress=lambda _: None)
    return root / "ol.sqlite"


@pytest.fixture()
def cards_dir(tmp_path: Path) -> Path:
    root = tmp_path / "digitized"
    (root / "json").mkdir(parents=True)
    (root / "pages").mkdir()
    for data in (AUSTEN, DRYDEN, {"page": 1500, "status": "blank", "card": None}):
        (root / "json" / f"page-{data['page']:04d}.json").write_text(json.dumps(data))
        (root / "pages" / f"page-{data['page']:04d}.png").write_bytes(PNG)
    return root


@pytest.fixture()
def loaded(conn, settings, make_lookup, mirror_file, cards_dir):
    """The two cards imported, matched against the mirror and enriched."""
    lookup = make_lookup(openlibrary_mirror=mirror_file)
    for _, obs in iter_folder(cards_dir):
        if obs is not None:
            intake.record(conn, obs)
    tally = intake.process_pending(conn, replace(settings, openlibrary_mirror=mirror_file), lookup)
    editions.enrich_all(conn, lookup.mirror, only_cards=True)
    return lookup, tally


def test_card_page_maps_onto_an_observation(cards_dir: Path):
    found = {p.stem: o for p, o in iter_folder(cards_dir)}
    assert found["page-1500"] is None                         # a blank page is skipped, not an error
    obs = found["page-2379"]
    assert (obs.source, obs.source_ref, obs.title, obs.authors) == ("card", "page-2379", "Mansfield Park", ["Austen, Jane"])
    assert (obs.publisher, obs.binding, obs.section, obs.price_cents, obs.quantity, obs.receive) == ("Penguin", "paperback", "Brit", 350, 2, 0)
    assert "received 3-84 × 2" in obs.notes and "count 9.84: on hand 2" in obs.notes and "discount 41%" in obs.notes
    assert obs.raw["card"]["inventory"][0]["on_hand"] == 2 and obs.raw["image"] == "pages/page-2379.png"
    assert observation({"page": 7, "card": {"title": None, "authors": []}}) is None


def test_cards_match_from_the_mirror_and_editions_rank_on_the_card(conn, loaded, web):
    _, tally = loaded
    assert tally["accepted"] == 2 and web.calls == []
    austen = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-2379'").fetchone()["book_id"]
    ranked = editions.editions_of(conn, austen)
    top = ranked[0]
    assert top["isbn13"] == isbnlib.to_isbn13(PENGUIN_MP) and top["probable"] and not top["confirmed"]
    assert any("Penguin" in e for e in top["evidence"]) and any("before the shop received it in 1984" in e for e in top["evidence"])
    # the Penguin Classics printing of 1996, after the card's 1984, is not ranked at all
    assert ranked and all(e["published_year"] is None or e["published_year"] <= 1984 for e in ranked)
    book = conn.execute("SELECT * FROM books WHERE id = ?", (austen,)).fetchone()
    assert book["isbn13"] is None                              # probable is not certain
    assert book["description"] == "Fanny Price grows up at Mansfield." and book["publisher"] == "Penguin Books"

    dryden = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-3000'").fetchone()["book_id"]
    top = editions.editions_of(conn, dryden)[0]
    assert top["isbn13"] == isbnlib.to_isbn13(MIDLAND) and top["probable"]
    assert any("code MB22 is in its series" in e for e in top["evidence"])


def test_search_finds_a_book_by_a_probable_editions_isbn(conn, loaded):
    from bookstore import search

    found = search.search(conn, PENGUIN_MP)                   # a bare ISBN is read as isbn:
    assert [b["title"] for b in found["items"]] == ["Mansfield Park"]


@pytest.fixture()
def client(conn, settings, loaded, mirror_file, cards_dir):
    lookup, _ = loaded
    app_settings = replace(settings, openlibrary_mirror=mirror_file, card_images=cards_dir)
    with TestClient(create_app(app_settings, conn=conn, lookup=lookup)) as test_client:
        yield test_client


def test_book_api_shows_card_editions_and_image(client, conn):
    austen = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-2379'").fetchone()["book_id"]
    book = client.get(f"/api/v1/books/{austen}").json()
    assert book["editions"][0]["probable"] and book["editions"][0]["edition_id"] == "OL100M"
    card = book["cards"][0]
    assert card["page"] == 2379 and card["card"]["section"] == "Brit" and card["card"]["inventory"][0]["on_hand"] == 2
    image = client.get(card["image"])
    assert image.status_code == 200 and image.headers["content-type"] == "image/png" and image.content == PNG
    assert "brit" in book["tags"] and "Inventory cards 1978-1984" in book["collections"]
    assert client.get("/api/v1/search", params={"q": f"isbn:{PENGUIN_MP}"}).json()["items"][0]["id"] == str(austen)


def test_card_image_stays_inside_the_card_folder(client, conn):
    scan = conn.execute("SELECT id, raw FROM scans WHERE source_ref = 'page-2379'").fetchone()
    raw = json.loads(scan["raw"])
    raw["image"] = "../../etc/passwd"
    conn.execute("UPDATE scans SET raw = ? WHERE id = ?", (json.dumps(raw), scan["id"]))
    assert client.get(f"/api/v1/scans/{scan['id']}/image").status_code == 404


def test_confirming_an_edition_makes_it_the_books_isbn(client, conn, loaded):
    lookup, _ = loaded
    austen = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-2379'").fetchone()["book_id"]
    book = client.post(f"/api/v1/books/{austen}/editions/OL100M/confirm").json()
    assert book["isbn13"] == isbnlib.to_isbn13(PENGUIN_MP) and book["verified"]
    assert [e["confirmed"] for e in book["editions"]][0] is True
    assert client.post(f"/api/v1/books/{austen}/editions/OL999M/confirm").status_code in (404, 409, 422)
    editions.enrich_book(conn, lookup.mirror, austen)             # re-ranking keeps what a person confirmed
    assert any(e["confirmed"] for e in editions.editions_of(conn, austen))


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


def test_an_outside_reviewers_verdicts_on_the_review_queue(conn, settings, make_lookup, mirror_file, tmp_path):
    """The cards in review go out as a sheet; the verdicts come back and are applied on the same terms as the
    matcher's: a match is accepted only if the work exists and was in print by the card's date."""
    from typer.testing import CliRunner

    from bookstore.cli import app as cli_app
    from bookstore.models import Observation
    from bookstore.rematch import apply_verdicts, review_sheet

    lookup = make_lookup(openlibrary_mirror=mirror_file)
    ids = {}
    for title, authors in (("MYTH RELIG & MOTHER RT", ["Bachofen, JJ"]), ("MANSFIELD PK", ["?"]), ("A LOST BOOK", ["Nobody"]), ("SMUDGE", [])):
        scan_id, _ = intake.record(conn, Observation(source="card", source_ref=title, title=title, authors=authors, published_by=1984))
        conn.execute("UPDATE scans SET status = 'review', candidates = '[]' WHERE id = ?", (scan_id,))
        ids[title] = scan_id
    sheet = review_sheet(conn, lookup.mirror)
    assert [card["scan"] for card in sheet] == list(ids.values())
    assert "OL13W" in [c["work"] for c in sheet[0]["candidates"]]          # found by searching the card's words

    verdicts = [
        {"scan": ids["MYTH RELIG & MOTHER RT"], "decision": "match", "work": "OL13W", "confidence": "high", "reason": "Bachofen's essays", "book": "Myth, Religion, and Mother Right"},
        {"scan": ids["MANSFIELD PK"], "decision": "match", "work": "OL11W", "confidence": "high", "reason": "the stray record", "book": "Mansfield Park"},
        {"scan": ids["A LOST BOOK"], "decision": "match", "work": "OL999W", "confidence": "high", "reason": "made up", "book": "?"},
        {"scan": ids["SMUDGE"], "decision": "unsure", "work": None, "confidence": "low", "reason": "unreadable", "book": "?"},
    ]
    dry = apply_verdicts(conn, lookup.mirror, verdicts, reviewer="reviewer-x", apply=False)
    assert (dry["accepted"], dry["suggested"], dry["unsure"], dry["unknown work"]) == (1, 1, 1, 1)
    assert conn.execute("SELECT COUNT(*) FROM scan_rematches").fetchone()[0] == 0          # a dry run writes nothing
    done = apply_verdicts(conn, lookup.mirror, verdicts, reviewer="reviewer-x")
    assert any("OL11W has no edition by 1984" in p for p in done["problems"]) and any("OL999W" in p for p in done["problems"])
    accepted = intake.get_scan(conn, ids["MYTH RELIG & MOTHER RT"])
    assert (accepted["status"], accepted["resolution"]) == ("accepted", "reviewer")
    later = intake.get_scan(conn, ids["MANSFIELD PK"])
    assert later["status"] == "review" and later["note"].startswith("reviewer-x: #1 Mansfield Park") and later["candidates"][0]["work_key"].endswith("OL11W")
    assert intake.get_scan(conn, ids["SMUDGE"])["note"] == "reviewer-x: unsure — unreadable Reads as: ?."
    kept = [r["decision"] for r in conn.execute("SELECT decision FROM scan_rematches ORDER BY scan_id")]
    assert kept == ["accepted", "suggested", "none"]

    from bookstore.db import connect

    disk = connect(settings.db_path)   # the command line, on a catalog of its own
    on_disk, _ = intake.record(disk, Observation(source="card", source_ref="x", title="MYTH RELIG & MOTHER RT", authors=["Bachofen, JJ"]))
    disk.execute("UPDATE scans SET status = 'review', candidates = '[]' WHERE id = ?", (on_disk,))
    disk.close()
    out = CliRunner().invoke(cli_app, ["--db", str(settings.db_path), "--offline", "review", "sheet"],
                             env={"BOOKSTORE_OPENLIBRARY_MIRROR": str(mirror_file)})
    assert out.exit_code == 0 and json.loads(out.output.strip().splitlines()[0])["scan"] == on_disk


def test_a_reviewer_can_give_a_volume_a_book_of_its_own(conn, make_lookup, mirror_file):
    from bookstore.models import Observation
    from bookstore.rematch import apply_verdicts

    lookup = make_lookup(openlibrary_mirror=mirror_file)
    ids = []
    for title in ("MYTH RELIGION & MOTHER RIGHT I", "MYTH RELIGION & MOTHER RIGHT II"):
        scan_id, _ = intake.record(conn, Observation(source="card", source_ref=title, title=title, authors=["Bachofen, JJ"], published_by=1984))
        conn.execute("UPDATE scans SET status = 'review', candidates = '[]' WHERE id = ?", (scan_id,))
        ids.append(scan_id)
    verdicts = [{"scan": ids[0], "decision": "match", "work": "OL13W", "confidence": "high", "reason": "volume I"},
                {"scan": ids[1], "decision": "match", "work": "OL13W", "confidence": "high", "reason": "volume II, recorded with the set",
                 "separate": True, "title": "Myth, Religion, and Mother Right, Volume II"}]
    assert apply_verdicts(conn, lookup.mirror, verdicts, reviewer="reviewer-x")["accepted"] == 2
    books = [intake.get_scan(conn, i)["book_id"] for i in ids]
    assert books[0] != books[1]
    titles = [r["title"] for r in conn.execute("SELECT title FROM books WHERE id IN (?, ?) ORDER BY id", books)]
    assert titles == ["Myth, religion, and mother right", "Myth, Religion, and Mother Right, Volume II"]
