"""The local Open Library mirror: built from dump files in Open Library's own line format, then queried
directly and through ``Lookup`` (which must not touch the network while it has a mirror)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bookstore.core import isbn as isbnlib
from bookstore.core.errors import Unavailable
from bookstore.core.records import Observation
from bookstore.enrich import Lookup, find_candidates
from bookstore.enrich.mirror import Mirror
from tests.fixtures_intake import MIDLAND, PENGUIN_MP, make_lookup, mirror_file  # noqa: F401


@pytest.fixture()
def mirror(mirror_file: Path):  # noqa: F811
    m = Mirror(mirror_file)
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


def test_lookup_answers_from_the_mirror_without_the_network(web, make_lookup, mirror_file: Path):  # noqa: F811
    lookup: Lookup = make_lookup(openlibrary_mirror=mirror_file)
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


def test_a_missing_mirror_file_is_a_service_that_is_off(make_lookup, tmp_path):  # noqa: F811
    with pytest.raises(Unavailable, match="names no mirror file") as caught:
        make_lookup(openlibrary_mirror=tmp_path / "nowhere.sqlite")
    assert caught.value.code == "mirror.unavailable"


def test_the_mirror_module_imports_without_django():
    """The build's worker processes import enrich.mirror bare: it, and enrich itself, must not need Django set up."""
    import subprocess
    import sys

    code = "import bookstore.enrich.mirror, bookstore.enrich.matcher, bookstore.enrich; print('ok')"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={"PATH": "", "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
    assert done.stdout.strip() == "ok", done.stderr
