"""The local Open Library mirror: built from dump files in Open Library's own line format, then queried
directly and through ``Lookup`` (which must not touch the network while it has a mirror)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from bookstore import isbn as isbnlib
from bookstore.enrich import Lookup, find_candidates
from bookstore.enrich.mirror import Mirror, build
from bookstore.models import Observation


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


@pytest.fixture(scope="module")
def mirror_path(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("ol")
    out = root / "openlibrary.sqlite"
    build(write_dumps(root / "dumps"), out, jobs=1, progress=lambda _: None)
    return out


@pytest.fixture()
def mirror(mirror_path: Path):
    m = Mirror(mirror_path)
    yield m
    m.close()


def test_build_counts_and_meta(mirror: Mirror):
    assert mirror.meta["dump"] == "2026-11-30"
    assert (mirror.meta["authors"], mirror.meta["works"], mirror.meta["editions"]) == ("4", "5", "7")
    work = mirror.work("openlibrary:/works/OL10W")
    assert work["edition_count"] == 3
    assert work["first_publish_year"] == 1966          # the earliest edition, as the work has no date of its own
    assert work["authors"] == "Jane Austen"
    assert work["cover_id"] == 555                     # -1 is Open Library's "no cover"


def test_search_prefers_the_real_work_over_stray_copies(mirror: Mirror):
    rows = mirror.search_works("Mansfield Park", "Austen, Jane")
    assert [r["id"] for r in rows] == [10]
    rows = mirror.search_works("Mansfield Park", None)
    assert rows[0]["id"] == 10                          # three editions beat one


def test_misread_title_and_author_still_found_by_rare_words(mirror: Mirror):
    # the card reads "MYTH, RELG & MOTHER RIGH T" by "Bashofen": the author search finds nothing,
    # and free text falls back to the rarer title words
    assert mirror.search_works("MYTH, RELG & MOTHER RIGH T", "Bashofen") == []
    rows = mirror.general("MYTH, RELG & MOTHER RIGH T Bashofen")
    assert rows and rows[0]["id"] == 13


def test_by_author_and_editions(mirror: Mirror):
    assert [r["id"] for r in mirror.by_author("Van Doren, Mark")] == [12]
    eds = {e.key: e for e in mirror.editions("openlibrary:/works/OL10W")}
    penguin = eds["openlibrary:/books/OL100M"]
    assert penguin.publishers == ["Penguin Books"] and penguin.year == 1966 and penguin.physical_format == "Paperback"
    assert penguin.isbn10 == PENGUIN_MP and penguin.isbn13 == isbnlib.to_isbn13(PENGUIN_MP)
    assert penguin.cover_url.endswith("/777-M.jpg")


def test_isbn_candidate_is_an_edition_with_its_works_details(mirror: Mirror):
    cand = mirror.isbn_candidate(isbnlib.to_isbn13(MIDLAND))
    assert cand.title == "John Dryden" and cand.subtitle == "a study of his poetry"
    assert cand.authors == ["Mark Van Doren"] and cand.publisher == "Indiana University Press" and cand.year == 1960
    assert cand.work_key == "openlibrary:/works/OL12W"
    assert mirror.isbn_candidate("9780000000002") is None


def test_lookup_answers_from_the_mirror_without_the_network(web, make_lookup, mirror_path: Path):
    lookup: Lookup = make_lookup(openlibrary_mirror=mirror_path)
    obs = Observation(source="card", title="Mansfield Park", authors=["Austen, Jane"])
    best = find_candidates(lookup, obs)[0]
    assert best.work_key == "openlibrary:/works/OL10W" and best.isbn13 is None
    assert best.description == "Fanny Price grows up at Mansfield." and "Fiction" in best.subjects
    assert best.score >= 0.88
    assert [c.isbn13 for c in lookup.by_isbn(PENGUIN_MP)] == [isbnlib.to_isbn13(PENGUIN_MP)]
    assert web.calls == []


def test_a_works_first_year_reads_past_junk_dates(tmp_path):
    """Open Library keeps the earliest date it holds for a work, junk or not: a lone edition dated 1709 makes
    Green Hills of Africa older than Hemingway. The first year skips what the author's birth rules out, and,
    with no birth to go by, a lone date a century before every other."""
    import sqlite3

    from bookstore.enrich.mirror import SCHEMA, Mirror

    path = tmp_path / "ol.sqlite"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO authors (id, name, birth_date) VALUES (?, ?, ?)",
                   [(1, "Ernest Hemingway", "21 July 1899"), (2, "James Boswell", "1740"), (3, "Nobody Known", None),
                    (4, "Joseph Heller", "1 May 1923")])
    works = [(10, "Green Hills of Africa", "[1]", 1709, [1709, 1935, 1935, 1954]),
             (20, "Life of Johnson", "[2]", 1791, [1791, 1904, 1906]),          # a real gap: Open Library has nothing until 1904
             (30, "Catch-22", "[4]", 1904, [1961, 1961, 1962]),                 # the work's own date is the junk
             (40, "A Book", "[3]", 1640, [1640, 1955, 1960])]                   # a lone date centuries off, no birth known
    for wid, title, authors, first, years in works:
        db.execute("INSERT INTO works (id, title, author_ids, first_publish_year, edition_count) VALUES (?, ?, ?, ?, ?)",
                   (wid, title, authors, first, len(years)))
        db.executemany("INSERT INTO editions (work_id, title, publish_year) VALUES (?, ?, ?)", [(wid, title, y) for y in years])
    db.commit()
    db.close()
    mirror = Mirror(path)
    assert mirror.first_year("openlibrary:/works/OL10W") == 1935     # 1709 is before Hemingway was born
    assert mirror.first_year("openlibrary:/works/OL20W") == 1791     # Boswell's own lifetime: kept
    assert mirror.first_year("openlibrary:/works/OL30W") == 1961     # 1904 is before Heller was twelve
    assert mirror.first_year("openlibrary:/works/OL40W") == 1955
