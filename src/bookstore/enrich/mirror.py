"""A local Open Library: the monthly data dumps (CC0) built into one SQLite file, queried in place of the API.

Open Library publishes every author, work and edition each month (tens of millions of records). With
``BOOKSTORE_OPENLIBRARY_MIRROR`` pointing at a file built from them, ``Lookup`` answers from it: no
request rate, no network, and edition-level detail (publisher, format, date, ISBNs, series) that the
search API does not give. ``bookstore mirror build`` makes the file; ``fetch_dumps.sh`` downloads.

The file keeps Open Library's numeric ids (``/works/OL45883W`` is work 45883) so it stays compact, and
full-text search runs on FTS5 over each work's title and author names.

It stays a SQLite file, apart from the shop's Postgres: it is a 29 GB read-only lookup table rebuilt
whole each month, not the shop's data, and this module needs no Django (the build's worker processes
import it bare).
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from ..core import isbn as isbnlib
from ..core.records import Candidate
from ..core.text import fold, similarity

SCHEMA_VERSION = "1"
COVERS = "https://covers.openlibrary.org/b/id/{}-M.jpg"
STOPWORDS = frozenset("a an and the of in on to for with by from at as or its is de la le les el der die das und".split())
# A term in more works than this is too common to search on alone: an OR over it would rank millions.
COMMON_TERM = 250_000

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE authors (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    birth_date      TEXT,
    death_date      TEXT,
    alternate_names TEXT
);
CREATE TABLE works (
    id                 INTEGER PRIMARY KEY,
    title              TEXT NOT NULL,
    subtitle           TEXT,
    author_ids         TEXT,
    authors            TEXT,
    first_publish_year INTEGER,
    subjects           TEXT,
    description        TEXT,
    cover_id           INTEGER,
    edition_count      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE editions (
    id              INTEGER PRIMARY KEY,
    work_id         INTEGER,
    title           TEXT,
    subtitle        TEXT,
    publishers      TEXT,
    publish_date    TEXT,
    publish_year    INTEGER,
    physical_format TEXT,
    pages           INTEGER,
    isbn13          TEXT,
    isbn10          TEXT,
    cover_id        INTEGER,
    language        TEXT,
    series          TEXT,
    lc_class        TEXT,
    dewey           TEXT,
    oclc            TEXT,
    lccn            TEXT,
    by_statement    TEXT
);
CREATE TABLE isbns (
    isbn13     TEXT NOT NULL,
    edition_id INTEGER NOT NULL
);
"""

# Built after the bulk load: an index filled in key order is far faster than one kept up row by row.
INDEXES = """
CREATE INDEX editions_work ON editions(work_id);
CREATE INDEX isbns_isbn ON isbns(isbn13);
CREATE INDEX isbns_edition ON isbns(edition_id);
"""

FULL_TEXT = """
CREATE VIRTUAL TABLE works_fts USING fts5(title, authors, content='works', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
INSERT INTO works_fts(works_fts) VALUES ('rebuild');
CREATE VIRTUAL TABLE works_vocab USING fts5vocab(works_fts, 'row');
"""


# ---------------------------------------------------------------- parsing one dump line (in a worker)

def _oid(key: Any) -> int | None:
    if isinstance(key, dict):
        key = key.get("key")
    m = re.search(r"OL(\d+)[AWM]$", key or "") if isinstance(key, str) else None
    return int(m.group(1)) if m else None


def _text(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("value")
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _year(value: Any) -> int | None:
    m = re.search(r"\b(1[0-9]\d\d|20\d\d)\b", str(value or ""))
    return int(m.group(1)) if m else None


def _strings(value: Any, limit: int = 40) -> list[str]:
    if not isinstance(value, list):
        return []
    out = [" ".join(v.split()) for v in value if isinstance(v, str) and v.strip()]
    return out[:limit]


def _first_cover(value: Any) -> int | None:
    for c in value or []:
        if isinstance(c, int) and c > 0:
            return c
    return None


def parse_author(doc: dict[str, Any]) -> tuple | None:
    oid, name = _oid(doc.get("key")), _text(doc.get("name"))
    if oid is None or not name:
        return None
    alt = _strings(doc.get("alternate_names"), 10)
    return (oid, name, _text(doc.get("birth_date")), _text(doc.get("death_date")), json.dumps(alt) if alt else None)


def parse_work(doc: dict[str, Any]) -> tuple | None:
    oid, title = _oid(doc.get("key")), _text(doc.get("title"))
    if oid is None or not title:
        return None
    author_ids = []
    for role in doc.get("authors") or []:
        a = _oid(role.get("author") if isinstance(role, dict) else role)
        if a is not None and a not in author_ids:
            author_ids.append(a)
    subjects = _strings(doc.get("subjects"), 40)
    description = _text(doc.get("description"))
    return (oid, title, _text(doc.get("subtitle")), author_ids, _year(doc.get("first_publish_date")),
            json.dumps(subjects) if subjects else None, description[:4000] if description else None,
            _first_cover(doc.get("covers")))


def parse_edition(doc: dict[str, Any]) -> tuple | None:
    oid = _oid(doc.get("key"))
    if oid is None:
        return None
    works = doc.get("works") or []
    work_id = _oid(works[0]) if works else None
    isbn13s: list[str] = []
    for raw in list(doc.get("isbn_13") or []) + list(doc.get("isbn_10") or []):
        n = isbnlib.normalize(raw) if isinstance(raw, str) else None
        if n and n not in isbn13s:
            isbn13s.append(n)
    isbn10 = next((isbnlib.to_isbn10(i) for i in isbn13s if isbnlib.to_isbn10(i)), None)
    languages = [_oid_lang(x) for x in doc.get("languages") or []]
    pages = doc.get("number_of_pages")

    def joined(name: str, n: int = 5) -> str | None:
        return "; ".join(_strings(doc.get(name), n)) or None

    return (oid, work_id, _text(doc.get("title")), _text(doc.get("subtitle")), joined("publishers"),
            _text(doc.get("publish_date")), _year(doc.get("publish_date")), _text(doc.get("physical_format")),
            pages if isinstance(pages, int) and 0 < pages < 20000 else None, isbn13s[0] if isbn13s else None, isbn10,
            _first_cover(doc.get("covers")), next((x for x in languages if x), None), joined("series", 3),
            joined("lc_classifications", 2), joined("dewey_decimal_class", 2), joined("oclc_numbers", 2),
            joined("lccn", 2), _text(doc.get("by_statement")), isbn13s)


def _oid_lang(value: Any) -> str | None:
    key = value.get("key") if isinstance(value, dict) else None
    return key.rsplit("/", 1)[-1] if isinstance(key, str) else None


PARSERS: dict[str, Callable[[dict[str, Any]], tuple | None]] = {
    "author": parse_author, "work": parse_work, "edition": parse_edition,
}


def _parse_batch(kind: str, lines: list[bytes]) -> list[tuple]:
    parse, out = PARSERS[kind], []
    for line in lines:
        try:
            row = parse(json.loads(line.rsplit(b"\t", 1)[-1]))
        except ValueError:
            continue
        if row is not None:
            out.append(row)
    return out


# ---------------------------------------------------------------- building

def _lines(path: Path) -> Iterator[bytes]:
    """The dump's lines, decompressed by an external gzip when there is one (several times faster)."""
    try:
        proc = subprocess.Popen(["gzip", "-dc", str(path)], stdout=subprocess.PIPE, bufsize=1 << 20)
    except FileNotFoundError:
        with gzip.open(path, "rb") as fh:
            yield from fh
        return
    assert proc.stdout is not None
    yield from proc.stdout
    if proc.wait() != 0:
        raise OSError(f"gzip failed on {path}")


def _batches(lines: Iterable[bytes], size: int) -> Iterator[list[bytes]]:
    batch: list[bytes] = []
    for line in lines:
        batch.append(line)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _rows(kind: str, path: Path, jobs: int, batch: int = 20_000) -> Iterator[list[tuple]]:
    if jobs <= 1:
        for lines in _batches(_lines(path), batch):
            yield _parse_batch(kind, lines)
        return
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        pending = []
        for lines in _batches(_lines(path), batch):
            pending.append(pool.submit(_parse_batch, kind, lines))
            while len(pending) >= jobs * 3:
                yield pending.pop(0).result()
        for fut in pending:
            yield fut.result()


def find_dumps(folder: Path) -> dict[str, Path]:
    """``ol_dump_{authors,works,editions}_*.txt.gz`` in ``folder`` (the newest of each)."""
    found = {}
    for kind in ("authors", "works", "editions"):
        files = sorted(folder.glob(f"ol_dump_{kind}_*.txt.gz"))
        if not files:
            raise FileNotFoundError(f"no ol_dump_{kind}_*.txt.gz in {folder}")
        found[kind] = files[-1]
    return found


def build(folder: Path, out: Path, *, jobs: int = 8, progress: Callable[[str], None] = print) -> dict[str, Any]:
    """Build the mirror at ``out`` from the dumps in ``folder``. Writes to ``out.tmp``, then renames."""
    dumps = find_dumps(folder)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.unlink(missing_ok=True)
    # sorting tens of millions of rows spills to temporary files: put them beside the output, not in /tmp
    os.environ.setdefault("SQLITE_TMPDIR", str(out.resolve().parent))
    conn = sqlite3.connect(tmp)
    conn.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA locking_mode=EXCLUSIVE;"
                       "PRAGMA temp_store=FILE; PRAGMA cache_size=-4000000;")
    conn.executescript(SCHEMA)
    # The dumps come in key-string order, which is random against the numeric ids: rows go first into
    # unindexed staging tables (pure appends), then into the real tables in id order (sequential).
    conn.executescript("CREATE TABLE works_stage AS SELECT * FROM works WHERE 0; CREATE TABLE editions_stage AS SELECT * FROM editions WHERE 0;")
    started = time.time()
    counts: dict[str, int] = {}

    def tick(kind: str, n: int) -> None:
        if n % 1_000_000 < 20_000:
            progress(f"  {kind}: {n:,} ({time.time() - started:.0f} s)")

    names: dict[int, str] = {}
    n = 0
    for rows in _rows("author", dumps["authors"], jobs):
        conn.executemany("INSERT OR REPLACE INTO authors VALUES (?,?,?,?,?)", rows)
        for row in rows:
            names[row[0]] = row[1]
        n += len(rows)
        tick("authors", n)
    counts["authors"] = n
    progress(f"authors: {n:,}")

    n = 0
    for rows in _rows("work", dumps["works"], jobs):
        conn.executemany(
            "INSERT INTO works_stage (id, title, subtitle, author_ids, authors, first_publish_year, subjects, description, cover_id, "
            "edition_count) VALUES (?,?,?,?,?,?,?,?,?,0)",
            [(r[0], r[1], r[2], json.dumps(r[3]) if r[3] else None,
              "; ".join(names[a] for a in r[3] if a in names) or None, r[4], r[5], r[6], r[7]) for r in rows],
        )
        n += len(rows)
        tick("works", n)
    names.clear()
    conn.execute("INSERT OR REPLACE INTO works SELECT * FROM works_stage ORDER BY id")
    conn.execute("DROP TABLE works_stage")
    counts["works"] = conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
    progress(f"works: {n:,} read, {counts['works']:,} kept ({time.time() - started:.0f} s)")

    n = 0
    for rows in _rows("edition", dumps["editions"], jobs):
        conn.executemany("INSERT INTO editions_stage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [r[:-1] for r in rows])
        conn.executemany("INSERT INTO isbns VALUES (?,?)", [(i, r[0]) for r in rows for i in r[-1]])
        n += len(rows)
        tick("editions", n)
    conn.execute("INSERT OR REPLACE INTO editions SELECT * FROM editions_stage ORDER BY id")
    conn.execute("DROP TABLE editions_stage")
    counts["editions"] = conn.execute("SELECT COUNT(*) FROM editions").fetchone()[0]
    progress(f"editions: {n:,} read, {counts['editions']:,} kept ({time.time() - started:.0f} s); indexing")

    conn.executescript(INDEXES)
    conn.executescript("""
        CREATE TEMP TABLE per_work AS
            SELECT work_id, COUNT(*) AS n, MIN(publish_year) AS first FROM editions WHERE work_id IS NOT NULL GROUP BY work_id;
        UPDATE works SET edition_count = per_work.n,
                         first_publish_year = COALESCE(MIN(works.first_publish_year, per_work.first), per_work.first, works.first_publish_year)
            FROM per_work WHERE per_work.work_id = works.id;
        DROP TABLE per_work;
    """)
    progress(f"edition counts done ({time.time() - started:.0f} s); full-text index")
    conn.executescript(FULL_TEXT)
    counts["isbns"] = conn.execute("SELECT COUNT(*) FROM isbns").fetchone()[0]
    dated = re.search(r"\d{4}-\d{2}-\d{2}", dumps["editions"].name)
    meta = {"schema": SCHEMA_VERSION, "dump": dated.group(0) if dated else dumps["editions"].name,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **{k: str(v) for k, v in counts.items()}}
    conn.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
    conn.execute("ANALYZE")
    conn.commit()
    conn.close()
    tmp.replace(out)
    progress(f"built {out} in {time.time() - started:.0f} s")
    return meta


# ---------------------------------------------------------------- querying

@dataclass
class Edition:
    key: str
    work_key: str | None
    title: str | None
    subtitle: str | None
    publishers: list[str]
    publish_date: str | None
    year: int | None
    physical_format: str | None
    pages: int | None
    isbn13: str | None
    isbn10: str | None
    cover_url: str | None
    language: str | None
    series: str | None
    lc_class: str | None
    dewey: str | None
    isbns: list[str] = field(default_factory=list)


def _terms(text: str | None) -> list[str]:
    return [t for t in re.findall(r"\w+", fold(text)) if t]


def _phrase(terms: Iterable[str]) -> str:
    return " ".join(f'"{t}"' for t in terms)


def _born(text: str | None) -> int | None:
    """A birth year from Open Library's free text: "1 May 1923", "c. 1564", "384 BC"."""
    m = re.search(r"(\d{3,4})\s*(B\.?\s*C)?", text or "", re.I)
    if not m:
        return None
    return -int(m.group(1)) if m.group(2) else int(m.group(1))


def _surname(author: str) -> list[str]:
    """The tokens to require of an author: the surname ("Austen, Jane" or "Jane Austen" -> austen)."""
    author = author.strip()
    if "," in author:
        return _terms(author.split(",", 1)[0])[-2:]
    parts = _terms(re.sub(r"\(.*?\)", "", author))
    parts = [p for p in parts if len(p) > 1]
    return parts[-1:] if parts else []


class Mirror:
    """Read-only queries on a built mirror. Thread-safe for reads (one connection per call site lock)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(f"no Open Library mirror at {self.path}")
        self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.meta = {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM meta")}

    def close(self) -> None:
        self.conn.close()

    # -- full-text search over works ------------------------------------------------------------
    def _common(self, term: str) -> bool:
        row = self.conn.execute("SELECT doc FROM works_vocab WHERE term = ?", (term,)).fetchone()
        return bool(row and row["doc"] > COMMON_TERM)

    def _works(self, match: str, limit: int, order: str = "rank") -> list[sqlite3.Row]:
        order_by = "bm25(works_fts, 10.0, 4.0)" if order == "rank" else "w.edition_count DESC"
        try:
            return self.conn.execute(
                f"SELECT w.* FROM works_fts JOIN works w ON w.id = works_fts.rowid WHERE works_fts MATCH ? "
                f"ORDER BY {order_by} LIMIT ?", (match, limit)).fetchall()
        except sqlite3.OperationalError:
            return []

    def search_works(self, title: str | None, author: str | None, *, limit: int = 5) -> list[sqlite3.Row]:
        """Works by title and/or author: all title words first, then any of the rarer ones."""
        words = [t for t in _terms(title) if t not in STOPWORDS] or _terms(title)
        who = _surname(author) if author else []
        author_q = f"authors : ({_phrase(who)})" if who else ""
        rows: list[sqlite3.Row] = []
        if words:
            exact = f"title : ({_phrase(words)})" + (f" AND {author_q}" if author_q else "")
            rows = self._works(exact, 100)
            if not rows:
                rare = [w for w in words if not self._common(w)] or ([] if not author_q else words)
                if rare:
                    loose = f"title : ({' OR '.join(_phrase([w]) for w in rare)})" + (f" AND {author_q}" if author_q else "")
                    rows = self._works(loose, 100)
        elif author_q:
            rows = self._works(author_q, 100, order="editions")
        return self._best(rows, title, limit)

    def by_author(self, author: str, *, limit: int = 25) -> list[sqlite3.Row]:
        who = _surname(author)
        if not who:
            return []
        first = [t for t in _terms(author.split(",", 1)[1] if "," in author else author)
                 if t not in who and len(t) > 1][:1]
        rows = self._works(f"authors : ({_phrase(who + first)})", limit, order="editions") if first else []
        return rows or self._works(f"authors : ({_phrase(who)})", limit, order="editions")

    def general(self, text: str, *, limit: int = 5) -> list[sqlite3.Row]:
        words = [t for t in _terms(text) if t not in STOPWORDS]
        if not words:
            return []
        rows = self._works(_phrase(words), 100)
        if not rows:
            rare = [w for w in words if not self._common(w)]
            rows = self._works(" OR ".join(_phrase([w]) for w in rare), 100) if rare else []
        return self._best(rows, text, limit)

    @staticmethod
    def _best(rows: list[sqlite3.Row], title: str | None, limit: int) -> list[sqlite3.Row]:
        """Of the hits, the closest titles first, and among equals the work with the most editions.

        Open Library holds many stray copies of a famous work (one edition each); the real one has
        hundreds, and it should not lose its place to them.
        """
        if not title:
            return rows[:limit]

        def key(row: sqlite3.Row) -> tuple[float, float]:
            full = f"{row['title']}: {row['subtitle']}" if row["subtitle"] else row["title"]
            sim = max(similarity(title, row["title"]), similarity(title, full))
            return (round(sim, 1), math.log1p(row["edition_count"] or 0))

        return sorted(rows, key=key, reverse=True)[:limit]

    # -- records --------------------------------------------------------------------------------
    def work(self, work_key: str) -> sqlite3.Row | None:
        oid = _oid(work_key.split(":", 1)[-1])
        return self.conn.execute("SELECT * FROM works WHERE id = ?", (oid,)).fetchone() if oid is not None else None

    def first_year(self, work_key: str) -> int | None:
        """The year a work was first published, read past Open Library's junk dates. The work record keeps the
        earliest of its own date and its editions', so one stray edition dated 1709 makes *Green Hills of Africa*
        older than Hemingway. Two rules, both cautious, since Open Library often holds a first edition and then
        nothing for decades:

        - a year before the first-named author's twelfth birthday is an error (a later translator or editor
          named beside them says nothing about it);
        - with no birth year to go by, a lone year more than a century before every other is an error (junk
          dates are centuries off: 1642, 1707, 1800 placeholders), given at least two others. With one, a long
          gap is real: Boswell's *Life of Johnson* (1791) has no edition in Open Library until 1904.
        """
        row = self.work(work_key)
        if row is None:
            return None
        years = sorted(r[0] for r in self.conn.execute(
            "SELECT publish_year FROM editions WHERE work_id = ? AND publish_year IS NOT NULL", (row["id"],)))
        own = row["first_publish_year"]
        if own is not None and (not years or own < years[0]):
            years.insert(0, own)                       # the work's own date, kept only where it is the earlier
        ids = json.loads(row["author_ids"]) if row["author_ids"] else []
        first = self.conn.execute("SELECT birth_date FROM authors WHERE id = ?", (ids[0],)).fetchone() if ids else None
        born = _born(first["birth_date"]) if first is not None else None
        if born is not None:
            years = [y for y in years if y >= born + 12]
        else:
            while len(years) >= 3 and years[1] - years[0] > 100 and years[0] != years[1]:
                years.pop(0)
        return years[0] if years else None

    def author_names(self, row: sqlite3.Row) -> list[str]:
        return [a for a in (row["authors"] or "").split("; ") if a]

    def editions(self, work_key: str, *, limit: int = 2000) -> list[Edition]:
        oid = _oid(work_key.split(":", 1)[-1])
        if oid is None:
            return []
        rows = self.conn.execute("SELECT * FROM editions WHERE work_id = ? LIMIT ?", (oid, limit)).fetchall()
        return [self._edition(r) for r in rows]

    def edition_by_isbn(self, isbn13: str) -> Edition | None:
        row = self.conn.execute("SELECT e.* FROM isbns i JOIN editions e ON e.id = i.edition_id WHERE i.isbn13 = ? "
                                "ORDER BY e.work_id IS NULL LIMIT 1", (isbn13,)).fetchone()
        return self._edition(row) if row else None

    def _edition(self, row: sqlite3.Row) -> Edition:
        isbns = [r["isbn13"] for r in self.conn.execute("SELECT isbn13 FROM isbns WHERE edition_id = ?", (row["id"],))]
        return Edition(
            key=f"openlibrary:/books/OL{row['id']}M",
            work_key=f"openlibrary:/works/OL{row['work_id']}W" if row["work_id"] else None,
            title=row["title"], subtitle=row["subtitle"],
            publishers=[p for p in (row["publishers"] or "").split("; ") if p],
            publish_date=row["publish_date"], year=row["publish_year"], physical_format=row["physical_format"],
            pages=row["pages"], isbn13=row["isbn13"], isbn10=row["isbn10"],
            cover_url=COVERS.format(row["cover_id"]) if row["cover_id"] else None,
            language=row["language"], series=row["series"], lc_class=row["lc_class"], dewey=row["dewey"],
            isbns=isbns,
        )

    def candidate(self, row: sqlite3.Row) -> Candidate:
        """A work as the matcher's Candidate: never with an ISBN (a work has many editions)."""
        subjects = json.loads(row["subjects"]) if row["subjects"] else []
        return Candidate(
            provider="openlibrary", title=row["title"], subtitle=row["subtitle"], authors=self.author_names(row)[:6],
            year=row["first_publish_year"], subjects=subjects[:25], description=row["description"],
            cover_url=COVERS.format(row["cover_id"]) if row["cover_id"] else None,
            work_key=f"openlibrary:/works/OL{row['id']}W", edition_count=row["edition_count"],
        )

    def isbn_candidate(self, isbn13: str) -> Candidate | None:
        """The edition behind an ISBN, with its work's description and subjects."""
        ed = self.edition_by_isbn(isbn13)
        if ed is None:
            return None
        work = self.work(ed.work_key) if ed.work_key else None
        base = self.candidate(work) if work is not None else Candidate(provider="openlibrary", title=ed.title or "")
        base.title = ed.title or base.title
        base.subtitle = ed.subtitle or base.subtitle
        base.isbn13, base.isbn10 = isbn13, ed.isbn10 if ed.isbn13 == isbn13 else isbnlib.to_isbn10(isbn13)
        base.publisher = ", ".join(ed.publishers) or None
        base.year = ed.year or base.year
        base.pages = ed.pages
        base.language = ed.language
        base.cover_url = ed.cover_url or base.cover_url
        return base
