"""Open Library and the shop as a property graph (Neo4j), for retrieval by people and by AI.

``export`` turns the Open Library mirror (and, asked to, the shop's catalog) into gzipped CSVs in the
shape ``neo4j-admin database import full`` reads; ``tools/graph/load_neo4j.sh`` runs that import in
a container. The graph:

    (:Author)-[:WROTE {position}]->(:Work)<-[:EDITION_OF]-(:Edition)-[:PUBLISHED_BY]->(:Publisher)
    (:Work)-[:ABOUT]->(:Subject)              (:Edition)-[:IN_SERIES {number}]->(:Series)
    (:ShopBook)-[:IS_WORK]->(:Work)           (:ShopBook)-[:PROBABLE_EDITION {score, probable, confirmed}]->(:Edition)
    (:Card)-[:DESCRIBES]->(:ShopBook)         (:ShopBook)-[:SHELVED_IN]->(:Section)
    (:Chapter)-[:CHAPTER_OF]->(:ShopBook)

The Open Library part is read from the mirror's SQLite file; the shop's layer from the shop's Postgres
database, through Django. ``Graph`` holds the read queries the MCP server and the app use (related
works, an ISBN's neighbourhood, vector search over embedded works) and ``embed_works`` fills the vector
index from Ollama. The ``neo4j`` driver is optional: ``pip install '1984-bookstore[graph]'``.

The bulk importer stores each ``:ID`` as a string, so a node's ``id`` is Open Library's number as text
(work ``OL66530W`` has ``id: "66530"``); every lookup here passes it that way.
"""

from __future__ import annotations

import csv
import gzip
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .core.errors import Unavailable
from .core.text import fold

ARRAY = "|"
HOUSE_WORDS = frozenset("the and of inc co ltd limited corp company publishers publisher publishing pub group".split())
SUBJECT_MAX = 25
NAME_MAX = 200     # a publisher or series name longer than this is spam (Open Library has some 50 KB ones)
WORK_KEY = re.compile(r"openlibrary:/works/OL(\d+)W")
EDITION_KEY = re.compile(r"openlibrary:/books/OL(\d+)M")

SCHEMA_CYPHER = [
    "CREATE INDEX work_id IF NOT EXISTS FOR (w:Work) ON (w.id)",
    "CREATE INDEX edition_id IF NOT EXISTS FOR (e:Edition) ON (e.id)",
    "CREATE INDEX author_id IF NOT EXISTS FOR (a:Author) ON (a.id)",
    "CREATE INDEX edition_isbn13 IF NOT EXISTS FOR (e:Edition) ON (e.isbn13)",
    "CREATE INDEX edition_isbn10 IF NOT EXISTS FOR (e:Edition) ON (e.isbn10)",
    "CREATE INDEX publisher_id IF NOT EXISTS FOR (p:Publisher) ON (p.id)",
    "CREATE INDEX subject_id IF NOT EXISTS FOR (s:Subject) ON (s.id)",
    "CREATE INDEX series_id IF NOT EXISTS FOR (s:Series) ON (s.id)",
    "CREATE INDEX shopbook_id IF NOT EXISTS FOR (b:ShopBook) ON (b.id)",
    "CREATE INDEX work_edition_count IF NOT EXISTS FOR (w:Work) ON (w.edition_count)",
    # exact names and titles, the way people (and models) write their queries
    "CREATE INDEX author_name IF NOT EXISTS FOR (a:Author) ON (a.name)",
    "CREATE INDEX work_title IF NOT EXISTS FOR (w:Work) ON (w.title)",
    "CREATE INDEX publisher_name IF NOT EXISTS FOR (p:Publisher) ON (p.name)",
    "CREATE INDEX subject_name IF NOT EXISTS FOR (s:Subject) ON (s.name)",
    "CREATE INDEX series_name IF NOT EXISTS FOR (s:Series) ON (s.name)",
    "CREATE FULLTEXT INDEX work_titles IF NOT EXISTS FOR (w:Work) ON EACH [w.title, w.subtitle]",
    "CREATE FULLTEXT INDEX author_names IF NOT EXISTS FOR (a:Author) ON EACH [a.name]",
    "CREATE FULLTEXT INDEX subject_names IF NOT EXISTS FOR (s:Subject) ON EACH [s.name]",
    "CREATE FULLTEXT INDEX publisher_names IF NOT EXISTS FOR (p:Publisher) ON EACH [p.name]",
    "CREATE VECTOR INDEX work_embeddings IF NOT EXISTS FOR (w:Work) ON w.embedding "
    "OPTIONS {indexConfig: {`vector.dimensions`: $dims, `vector.similarity_function`: 'cosine'}}",
]


class GraphUnavailable(Unavailable, RuntimeError):
    """No graph is configured (or its driver is not installed): 503 ``graph.unavailable``."""

    def __init__(self, message: str):
        super().__init__(message, code="graph.unavailable")


# ---------------------------------------------------------------- CSV export

def _key(text: str) -> str:
    return " ".join(t for t in re.findall(r"[a-z0-9]+", fold(text)) if t not in HOUSE_WORDS)


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.replace("\x00", "").split())
    return "" if value is None else value


class _Writer:
    """One gzipped CSV per node label or relationship type, header first (neo4j-admin's format)."""

    def __init__(self, folder: Path, name: str, header: list[str]):
        self.path = folder / f"{name}.csv.gz"
        self.fh = gzip.open(self.path, "wt", encoding="utf-8", newline="", compresslevel=1)
        self.out = csv.writer(self.fh, quoting=csv.QUOTE_MINIMAL)
        self.out.writerow(header)
        self.rows = 0

    def row(self, *values: Any) -> None:
        self.out.writerow([_clean(v) for v in values])
        self.rows += 1

    def close(self) -> None:
        self.fh.close()


def _rows(conn: sqlite3.Connection, sql: str, size: int = 50_000) -> Iterator[sqlite3.Row]:
    cur = conn.execute(sql)
    while True:
        batch = cur.fetchmany(size)
        if not batch:
            return
        yield from batch


def export(mirror_path: Path, out: Path, *, shop: bool = False, progress: Callable[[str], None] = print) -> dict[str, int]:
    """Write the graph's CSVs to ``out`` (nodes/ and relationships/), from the mirror and, with ``shop``,
    the shop's catalog. Returns rows written per file."""
    (out / "nodes").mkdir(parents=True, exist_ok=True)
    (out / "relationships").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f"file:{Path(mirror_path)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    started = time.time()
    n = lambda name, header: _Writer(out / "nodes", name, header)  # noqa: E731
    r = lambda name, header: _Writer(out / "relationships", name, header)  # noqa: E731
    writers: list[_Writer] = []

    def tick(what: str, i: int) -> None:
        if i % 2_000_000 == 0 and i:
            progress(f"  {what}: {i:,} ({time.time() - started:.0f} s)")

    try:
        authors = n("authors", ["id:ID(Author)", "key", "name", "birth_date", "death_date", ":LABEL"])
        writers.append(authors)
        for i, row in enumerate(_rows(conn, "SELECT id, name, birth_date, death_date FROM authors")):
            authors.row(row["id"], f"OL{row['id']}A", row["name"], row["birth_date"], row["death_date"], "Author")
            tick("authors", i)
        progress(f"authors: {authors.rows:,}")

        works = n("works", ["id:ID(Work)", "key", "title", "subtitle", "first_year:int", "edition_count:int", "cover_id:long",
                            "description", ":LABEL"])
        wrote = r("wrote", [":START_ID(Author)", ":END_ID(Work)", "position:int", ":TYPE"])
        about = r("about", [":START_ID(Work)", ":END_ID(Subject)", ":TYPE"])
        subjects: dict[str, str] = {}
        writers += [works, wrote, about]
        for i, row in enumerate(_rows(conn, "SELECT id, title, subtitle, author_ids, first_publish_year, edition_count, cover_id, "
                                            "description, subjects FROM works")):
            works.row(row["id"], f"OL{row['id']}W", row["title"], row["subtitle"], row["first_publish_year"], row["edition_count"],
                      row["cover_id"], (row["description"] or "")[:1500], "Work")
            for pos, author in enumerate(json.loads(row["author_ids"]) if row["author_ids"] else []):
                wrote.row(author, row["id"], pos, "WROTE")
            seen: set[str] = set()
            for subject in (json.loads(row["subjects"]) if row["subjects"] else [])[:SUBJECT_MAX]:
                name = subject.strip().rstrip(".").strip()
                key = fold(name)
                if not key or key in seen or len(key) > 200:
                    continue
                seen.add(key)
                subjects.setdefault(key, name)
                about.row(row["id"], key, "ABOUT")
            tick("works", i)
        progress(f"works: {works.rows:,}; subjects: {len(subjects):,}")
        subject_nodes = n("subjects", ["id:ID(Subject)", "name", ":LABEL"])
        writers.append(subject_nodes)
        for key, name in subjects.items():
            subject_nodes.row(key, name, "Subject")
        subjects.clear()

        editions = n("editions", ["id:ID(Edition)", "key", "title", "year:int", "publish_date", "format", "pages:int", "isbn13",
                                  "isbn10", "isbns:string[]", "cover_id:long", "language", "lc_class", "dewey", ":LABEL"])
        edition_of = r("edition_of", [":START_ID(Edition)", ":END_ID(Work)", ":TYPE"])
        published_by = r("published_by", [":START_ID(Edition)", ":END_ID(Publisher)", ":TYPE"])
        in_series = r("in_series", [":START_ID(Edition)", ":END_ID(Series)", "number", ":TYPE"])
        publishers: dict[str, str] = {}
        series: dict[str, str] = {}
        writers += [editions, edition_of, published_by, in_series]
        isbn_rows = _rows(conn, "SELECT edition_id, group_concat(isbn13, '|') AS isbns FROM isbns GROUP BY edition_id ORDER BY edition_id")
        pending = next(isbn_rows, None)
        for i, row in enumerate(_rows(conn, "SELECT * FROM editions ORDER BY id")):
            while pending is not None and pending["edition_id"] < row["id"]:
                pending = next(isbn_rows, None)
            isbns = pending["isbns"] if pending is not None and pending["edition_id"] == row["id"] else ""
            editions.row(row["id"], f"OL{row['id']}M", row["title"], row["publish_year"], row["publish_date"], row["physical_format"],
                         row["pages"], row["isbn13"], row["isbn10"], isbns, row["cover_id"], row["language"], row["lc_class"],
                         row["dewey"], "Edition")
            if row["work_id"]:
                edition_of.row(row["id"], row["work_id"], "EDITION_OF")
            for name in (row["publishers"] or "").split("; "):
                key = _key(name)
                if key and len(key) <= NAME_MAX:          # longer is spam pasted into the field, not a publisher
                    publishers.setdefault(key, name.strip())
                    published_by.row(row["id"], key, "PUBLISHED_BY")
            # Open Library writes a series as "Midland books ; MB 22": the name, then the number
            name, _, rest = (row["series"] or "").partition(";")
            name = re.sub(r"[\s,.;:]+$", "", name).strip()
            key = _key(name)
            if key and len(key) <= NAME_MAX:
                series.setdefault(key, name)
                in_series.row(row["id"], key, rest.split(";")[0].strip(), "IN_SERIES")
            tick("editions", i)
        progress(f"editions: {editions.rows:,}; publishers: {len(publishers):,}; series: {len(series):,}")
        for label, table in (("publishers", publishers), ("series", series)):
            w = n(label, [f"id:ID({'Publisher' if label == 'publishers' else 'Series'})", "name", ":LABEL"])
            writers.append(w)
            for key, name in table.items():
                w.row(key, name, "Publisher" if label == "publishers" else "Series")
        if shop:
            writers += _export_shop(n, r)
    finally:
        conn.close()
        for w in writers:
            w.close()
    counts = {f"{w.path.parent.name}/{w.path.name}": w.rows for w in writers}
    (out / "counts.json").write_text(json.dumps(counts, indent=1))
    progress(f"exported in {time.time() - started:.0f} s to {out}")
    return counts


# ---------------------------------------------------------------- the shop's layer, from its database

def _shop_books() -> list[dict[str, Any]]:
    """Every book with its authors (in order), its work's number, and its value and rarity."""
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute(
            """SELECT b.id, b.title, b.isbn13, b.published_year, b.publisher, b.binding, b.verified, b.work_key,
                      (SELECT string_agg(a.name, '; ' ORDER BY ba.position) FROM book_authors ba JOIN authors a ON a.id = ba.author_id
                        WHERE ba.book_id = b.id) AS authors,
                      v.value_cents, v.basis, v.total_cents, r.level, r.score
               FROM books b LEFT JOIN book_values v ON v.book_id = b.id LEFT JOIN book_rarity r ON r.book_id = b.id
               ORDER BY b.id""")
        columns = [c.name for c in cur.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
    for b in rows:
        m = WORK_KEY.fullmatch(b["work_key"] or "")
        b["work"] = int(m.group(1)) if m else None
    return rows


def _shop_cards() -> list[dict[str, Any]]:
    """The accepted inventory cards, each with what it says."""
    from .intake.models import Scan

    cards = []
    for scan_id, book_id, raw in (Scan.objects.filter(source="card", status="accepted", book__isnull=False).order_by("id")
                                  .values_list("id", "book_id", "raw")):
        raw = raw if isinstance(raw, dict) else {}
        c = raw.get("card") if isinstance(raw.get("card"), dict) else {}
        received = [x for x in c.get("received") or [] if isinstance(x, dict)]
        counts = [x for x in c.get("inventory") or [] if isinstance(x, dict)]
        cards.append({"id": scan_id, "book": book_id, "page": raw.get("page"), "title": c.get("title"), "author": c.get("author"),
                      "publisher": c.get("publisher"), "source": c.get("source"), "list_price": c.get("list_price"),
                      "cost": c.get("cost"), "discount": c.get("discount"), "binding": c.get("binding"), "section": c.get("section"),
                      "code": c.get("code"),
                      "received": [f"{x.get('date')} x{x.get('quantity_as_written') or '?'}" for x in received],
                      "counts": [f"{x.get('date')}: sold {x.get('sold')}, on hand {x.get('on_hand')}" for x in counts]})
    return cards


def _shop_editions() -> list[dict[str, Any]]:
    from .catalog.models import BookEdition

    eds = []
    for e in BookEdition.objects.order_by("book_id", "rank").values("book_id", "edition_key", "score", "rank", "probable", "confirmed"):
        m = EDITION_KEY.fullmatch(e["edition_key"] or "")
        if m:
            eds.append({"book": e["book_id"], "edition": int(m.group(1)), "score": e["score"], "rank": e["rank"],
                        "probable": bool(e["probable"]), "confirmed": bool(e["confirmed"])})
    return eds


def _export_shop(n: Callable, r: Callable) -> list[_Writer]:
    """The shop's own layer: its books, their cards, shelf sections and the editions the cards point to."""
    from .catalog.models import Tag

    books = n("shop_books", ["id:ID(ShopBook)", "title", "authors", "isbn13", "published_year:int", "publisher", "binding",
                             "verified:boolean", ":LABEL"])
    cards = n("cards", ["id:ID(Card)", "page:int", "title", "author", "publisher", "source", "list_price", "cost", "discount",
                        "binding", "section", "code", "received:string[]", "counts:string[]", ":LABEL"])
    sections = n("sections", ["id:ID(Section)", "name", ":LABEL"])
    is_work = r("is_work", [":START_ID(ShopBook)", ":END_ID(Work)", ":TYPE"])
    describes = r("describes", [":START_ID(Card)", ":END_ID(ShopBook)", ":TYPE"])
    shelved = r("shelved_in", [":START_ID(ShopBook)", ":END_ID(Section)", ":TYPE"])
    probable = r("probable_edition", [":START_ID(ShopBook)", ":END_ID(Edition)", "score:float", "rank:int", "probable:boolean",
                                      "confirmed:boolean", ":TYPE"])
    for b in _shop_books():
        books.row(b["id"], b["title"], b["authors"], b["isbn13"], b["published_year"], b["publisher"], b["binding"],
                  "true" if b["verified"] else "false", "ShopBook")
        if b["work"] is not None:
            is_work.row(b["id"], b["work"], "IS_WORK")
    seen_sections: set[str] = set()
    for book_id, tag in Tag.objects.order_by("book_id", "tag").values_list("book_id", "tag"):
        if tag not in seen_sections:
            seen_sections.add(tag)
            sections.row(tag, tag, "Section")
        shelved.row(book_id, tag, "SHELVED_IN")
    for c in _shop_cards():
        cards.row(c["id"], c["page"], c["title"], c["author"], c["publisher"], c["source"], c["list_price"], c["cost"], c["discount"],
                  c["binding"], c["section"], c["code"], ARRAY.join(c["received"]), ARRAY.join(c["counts"]), "Card")
        describes.row(c["id"], c["book"], "DESCRIBES")
    for e in _shop_editions():
        probable.row(e["book"], e["edition"], e["score"], e["rank"], "true" if e["probable"] else "false",
                     "true" if e["confirmed"] else "false", "PROBABLE_EDITION")
    return [books, cards, sections, is_work, describes, shelved, probable]


# ---------------------------------------------------------------- querying (Neo4j)

class Graph:
    """Read-only queries against the Neo4j graph."""

    def __init__(self, uri: str, user: str, password: str, database: str = "neo4j"):
        from neo4j import GraphDatabase  # optional dependency

        self.driver = GraphDatabase.driver(uri, auth=(user, password), notifications_min_severity="OFF")
        self.database = database

    def close(self) -> None:
        self.driver.close()

    def read(self, cypher: str, **params: Any) -> list[dict[str, Any]]:
        """Run a read-only query (the session refuses writes)."""
        from neo4j import READ_ACCESS

        with self.driver.session(database=self.database, default_access_mode=READ_ACCESS) as session:
            return session.execute_read(lambda tx: [r.data() for r in tx.run(cypher, **params)])

    def related_works(self, work_id: int, *, limit: int = 10) -> list[dict[str, Any]]:
        """Works near this one: by the same authors, then sharing the most subjects, weighted by how often
        each has been published (a crude but sturdy notion of importance)."""
        return self.read("""
            MATCH (w:Work {id: $id})
            CALL (w) {
              MATCH (w)<-[:WROTE]-(:Author)-[:WROTE]->(o:Work) WHERE o <> w
              RETURN o, 'same author' AS why, 3.0 AS weight
              UNION
              MATCH (w)-[:ABOUT]->(s:Subject)<-[:ABOUT]-(o:Work) WHERE o <> w AND COUNT { (s)<-[:ABOUT]-() } < 10000
              RETURN o, 'subject: ' + s.name AS why, 1.0 AS weight
            }
            WITH o, collect(DISTINCT why)[..4] AS reasons, sum(weight) AS score
            RETURN toInteger(o.id) AS work_id, o.title AS title, o.first_year AS year, o.edition_count AS editions,
                   [(a:Author)-[:WROTE]->(o) | a.name][..3] AS authors, reasons,
                   score + log(1 + coalesce(o.edition_count, 0)) / 3 AS score
            ORDER BY score DESC LIMIT $limit""", id=str(work_id), limit=limit)

    def edition(self, edition_id: int) -> list[dict[str, Any]]:
        """An edition with its work, publishers and the shop's books that point to it (resolve an ISBN
        to the edition id through the mirror's index first)."""
        return self.read("""
            MATCH (e:Edition {id: $id})
            OPTIONAL MATCH (e)-[:EDITION_OF]->(w:Work)
            OPTIONAL MATCH (e)-[:PUBLISHED_BY]->(p:Publisher)
            OPTIONAL MATCH (s:ShopBook)-[:PROBABLE_EDITION|IS_WORK]->(x) WHERE x IN [e, w]
            RETURN e {.*} AS edition, w {.id, .title, .first_year, .edition_count} AS work,
                   collect(DISTINCT p.name) AS publishers, collect(DISTINCT s.id) AS shop_books LIMIT 5""", id=str(edition_id))

    def semantic(self, vector: list[float], *, limit: int = 10, shop_only: bool = False) -> list[dict[str, Any]]:
        return self.read("""
            CALL db.index.vector.queryNodes('work_embeddings', $k, $vector) YIELD node AS w, score
            WHERE NOT $shop_only OR EXISTS { (:ShopBook)-[:IS_WORK]->(w) }
            RETURN toInteger(w.id) AS work_id, w.title AS title, w.first_year AS year, w.edition_count AS editions,
                   [(a:Author)-[:WROTE]->(w) | a.name][..3] AS authors,
                   [(s:ShopBook)-[:IS_WORK]->(w) | s.id] AS shop_books, score
            ORDER BY score DESC LIMIT $limit""", vector=vector, k=limit * (8 if shop_only else 2), limit=limit, shop_only=shop_only)


def work_text(title: str, subtitle: str | None, authors: Iterable[str], year: Any, subjects: Iterable[str], description: str | None) -> str:
    """What a work's embedding is made from."""
    parts = [title + (f": {subtitle}" if subtitle else "")]
    names = [a for a in authors if a]
    if names:
        parts.append("by " + ", ".join(names[:3]))
    if year:
        parts.append(f"first published {year}")
    subs = [s for s in subjects if s][:12]
    if subs:
        parts.append("subjects: " + "; ".join(subs))
    if description:
        parts.append(description[:600])
    return ". ".join(parts)


def connect(settings: Any) -> Graph:
    """The graph the settings name (``BOOKSTORE_NEO4J_URI``, ``BOOKSTORE_NEO4J_PASSWORD``)."""
    if not settings.neo4j_uri or not settings.neo4j_password:
        raise GraphUnavailable("no graph: set BOOKSTORE_NEO4J_URI and BOOKSTORE_NEO4J_PASSWORD (see tools/graph/load_neo4j.sh)")
    try:
        return Graph(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    except ImportError as exc:
        raise GraphUnavailable("no graph driver: pip install '1984-bookstore[graph]'") from exc


def create_schema(graph: Graph, *, dims: int = 768) -> list[str]:
    done = []
    with graph.driver.session(database=graph.database) as session:
        for statement in SCHEMA_CYPHER:
            session.run(statement, dims=dims).consume()
            done.append(statement.split(" IF NOT EXISTS")[0])
    return done


def works_to_embed(mirror: Any, *, shop: bool = True, min_editions: int, limit: int | None) -> list[int]:
    """The shop's works first (with ``shop``), then works by the same authors, then the most-published works."""
    ids: list[int] = []
    seen: set[int] = set()

    def add(work_id: int) -> None:
        if work_id not in seen:
            seen.add(work_id)
            ids.append(work_id)

    if shop:
        from .catalog.models import Book

        for key in Book.objects.filter(work_key__startswith="openlibrary:/works/OL").order_by("id").values_list("work_key", flat=True):
            m = WORK_KEY.fullmatch(key)
            if m:
                add(int(m.group(1)))
        authors: set[int] = set()
        for wid in list(ids):
            row = mirror.conn.execute("SELECT author_ids FROM works WHERE id = ?", (wid,)).fetchone()
            authors.update(json.loads(row["author_ids"]) if row and row["author_ids"] else [])
        for aid in sorted(authors):
            for r in mirror.conn.execute("SELECT w.id FROM works_fts f JOIN works w ON w.id = f.rowid WHERE works_fts MATCH ? "
                                         "AND w.author_ids LIKE ? ORDER BY w.edition_count DESC LIMIT 40",
                                         (f'authors : "{_author_name(mirror, aid)}"', f"%{aid}%")):
                add(r["id"])
    if min_editions:
        for r in mirror.conn.execute("SELECT id FROM works WHERE edition_count >= ? ORDER BY edition_count DESC"
                                     + (" LIMIT ?" if limit else ""), (min_editions, limit) if limit else (min_editions,)):
            add(r["id"])
    return ids[:limit] if limit else ids


def _author_name(mirror: Any, author_id: int) -> str:
    row = mirror.conn.execute("SELECT name FROM authors WHERE id = ?", (author_id,)).fetchone()
    return (row["name"] if row else "").replace('"', "")


def embed_works(graph: Graph, mirror: Any, ollama: Any, work_ids: list[int], *, batch: int = 64,
                progress: Callable[[int, int], None] | None = None) -> int:
    """Embed works (text from the mirror) into the graph's vector index. Returns how many."""
    done = 0
    for i in range(0, len(work_ids), batch):
        chunk = work_ids[i:i + batch]
        marks = ",".join("?" * len(chunk))
        rows = mirror.conn.execute(f"SELECT id, title, subtitle, authors, first_publish_year, subjects, description FROM works "
                                   f"WHERE id IN ({marks})", chunk).fetchall()
        texts = [work_text(r["title"], r["subtitle"], (r["authors"] or "").split("; "), r["first_publish_year"],
                           json.loads(r["subjects"]) if r["subjects"] else [], r["description"]) for r in rows]
        if not rows:
            continue
        vectors = ollama.embed(texts)
        with graph.driver.session(database=graph.database) as session:
            session.run("UNWIND $rows AS r MATCH (w:Work {id: r.id}) "
                        "CALL db.create.setNodeVectorProperty(w, 'embedding', r.v)",
                        rows=[{"id": str(r["id"]), "v": v} for r, v in zip(rows, vectors, strict=True)]).consume()
        done += len(rows)
        if progress:
            progress(done, len(work_ids))
    return done


def sync_shop(graph: Graph) -> dict[str, int]:
    """Replace the graph's shop layer (ShopBook, Card, Section, Chapter and their links) with the catalog as it is now.

    Chapters carry their titles, page ranges and word counts; the text inside the books stays in the
    shop's database.

    The Open Library part is bulk-imported once; the shop changes daily, so its few thousand nodes are
    rewritten through the driver instead of re-importing a hundred million.
    """
    from .catalog.models import Tag
    from .library.models import BookChapter

    books = [{"id": b["id"], "title": b["title"], "authors": b["authors"], "isbn13": b["isbn13"], "published_year": b["published_year"],
              "publisher": b["publisher"], "binding": b["binding"], "verified": bool(b["verified"]), "work": b["work"],
              "value_cents": b["value_cents"], "value_basis": b["basis"], "total_cents": b["total_cents"],
              "rarity": b["level"], "rarity_score": b["score"]} for b in _shop_books()]
    tags = [{"book": book_id, "tag": tag} for book_id, tag in Tag.objects.order_by("book_id", "tag").values_list("book_id", "tag")]
    cards = _shop_cards()
    eds = _shop_editions()
    chapters = [{"id": f"{ch['text_id']}-{ch['ordinal']}", "book": ch["text__book_id"], "ordinal": ch["ordinal"],
                 "title": ch["title"][:NAME_MAX], "first_page": ch["first_label"] or str(ch["first_sequence"]),
                 "last_page": ch["last_label"] or str(ch["last_sequence"]), "pages": ch["pages"], "words": ch["words"]}
                for ch in BookChapter.objects.order_by("text_id", "ordinal").values(
                    "text_id", "text__book_id", "ordinal", "title", "first_label", "first_sequence", "last_label", "last_sequence",
                    "pages", "words")]

    def chunks(rows: list[dict[str, Any]], size: int = 2000) -> Iterator[list[dict[str, Any]]]:
        for i in range(0, len(rows), size):
            yield rows[i:i + size]

    with graph.driver.session(database=graph.database) as session:
        session.run("MATCH (n) WHERE n:ShopBook OR n:Card OR n:Section OR n:Chapter DETACH DELETE n").consume()
        for rows in chunks(books):
            session.run("""UNWIND $rows AS r CREATE (b:ShopBook {id: r.id, title: r.title, authors: r.authors, isbn13: r.isbn13,
                           published_year: r.published_year, publisher: r.publisher, binding: r.binding, verified: r.verified,
                           value_cents: r.value_cents, value_basis: r.value_basis, total_cents: r.total_cents,
                           rarity: r.rarity, rarity_score: r.rarity_score})
                           WITH b, r WHERE r.work IS NOT NULL MATCH (w:Work {id: toString(r.work)}) CREATE (b)-[:IS_WORK]->(w)""",
                        rows=rows).consume()
        for rows in chunks(tags):
            session.run("""UNWIND $rows AS r MERGE (s:Section {id: r.tag}) ON CREATE SET s.name = r.tag
                           WITH s, r MATCH (b:ShopBook {id: r.book}) CREATE (b)-[:SHELVED_IN]->(s)""", rows=rows).consume()
        for rows in chunks(cards):
            session.run("""UNWIND $rows AS r MATCH (b:ShopBook {id: r.book})
                           CREATE (c:Card {id: r.id, page: r.page, title: r.title, author: r.author, publisher: r.publisher,
                                   source: r.source, list_price: r.list_price, cost: r.cost, discount: r.discount, binding: r.binding,
                                   section: r.section, code: r.code, received: r.received, counts: r.counts})-[:DESCRIBES]->(b)""",
                        rows=rows).consume()
        for rows in chunks(eds):
            session.run("""UNWIND $rows AS r MATCH (b:ShopBook {id: r.book}), (e:Edition {id: toString(r.edition)})
                           CREATE (b)-[:PROBABLE_EDITION {score: r.score, rank: r.rank, probable: r.probable, confirmed: r.confirmed}]->(e)""",
                        rows=rows).consume()
        for rows in chunks(chapters):
            session.run("""UNWIND $rows AS r MATCH (b:ShopBook {id: r.book})
                           CREATE (c:Chapter {id: r.id, book: r.book, ordinal: r.ordinal, title: r.title, first_page: r.first_page,
                                   last_page: r.last_page, pages: r.pages, words: r.words})-[:CHAPTER_OF]->(b)""",
                        rows=rows).consume()
    return {"books": len(books), "cards": len(cards), "sections": len({t["tag"] for t in tags}), "editions": len(eds),
            "chapters": len(chapters)}
