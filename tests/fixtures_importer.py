"""Test data for the SQLite importer: the old app's schema, exactly as its ``bookstore/db.py`` (release 0.1)
defined it, and a small shop written in it. The migrations are copied verbatim, never edited: they are what a
real shop's file was built by, so the importer is tested against the same tables, NOCASE uniques, CHECKs,
FTS triggers and generated column.
"""

from __future__ import annotations

import sqlite3
from array import array
from pathlib import Path

# -- the old schema, migrations 1 to 8 (bookstore/db.py at release 0.1) -------------------------------------
MIGRATIONS: list[str] = [
    # 1 — the catalog, inventory, organization, intake and tracking tables.
    """
    CREATE TABLE books (
        id             INTEGER PRIMARY KEY,
        isbn13         TEXT UNIQUE,
        isbn10         TEXT,
        title          TEXT NOT NULL,
        subtitle       TEXT,
        sort_title     TEXT NOT NULL,
        publisher      TEXT,
        published_year INTEGER,
        pages          INTEGER,
        language       TEXT,
        binding        TEXT,
        description    TEXT,
        cover_url      TEXT,
        work_key       TEXT,
        source         TEXT NOT NULL DEFAULT 'manual',
        confidence     REAL,
        verified       INTEGER NOT NULL DEFAULT 0,
        created_at     TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    );
    CREATE INDEX books_work_key ON books(work_key);
    CREATE INDEX books_sort_title ON books(sort_title);

    CREATE TABLE authors (
        id        INTEGER PRIMARY KEY,
        name      TEXT NOT NULL UNIQUE COLLATE NOCASE,
        sort_name TEXT NOT NULL
    );
    CREATE TABLE book_authors (
        book_id   INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        author_id INTEGER NOT NULL REFERENCES authors(id),
        position  INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (book_id, author_id)
    );
    CREATE TABLE subjects (
        id   INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE
    );
    CREATE TABLE book_subjects (
        book_id    INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        subject_id INTEGER NOT NULL REFERENCES subjects(id),
        PRIMARY KEY (book_id, subject_id)
    );
    CREATE TABLE tags (
        book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        tag     TEXT NOT NULL COLLATE NOCASE,
        PRIMARY KEY (book_id, tag)
    );
    CREATE TABLE collections (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
        description TEXT,
        created_at  TEXT NOT NULL
    );
    CREATE TABLE collection_books (
        collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
        book_id       INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        added_at      TEXT NOT NULL,
        PRIMARY KEY (collection_id, book_id)
    );
    CREATE TABLE locations (
        id         INTEGER PRIMARY KEY,
        path       TEXT NOT NULL UNIQUE COLLATE NOCASE,
        name       TEXT NOT NULL,
        parent_id  INTEGER REFERENCES locations(id),
        created_at TEXT NOT NULL
    );

    CREATE TABLE copies (
        id          INTEGER PRIMARY KEY,
        book_id     INTEGER NOT NULL REFERENCES books(id),
        sku         TEXT NOT NULL UNIQUE,
        condition   TEXT NOT NULL DEFAULT 'good'
                    CHECK (condition IN ('new','fine','very_good','good','fair','poor')),
        status      TEXT NOT NULL DEFAULT 'in_stock'
                    CHECK (status IN ('in_stock','reserved','sold','withdrawn')),
        location_id INTEGER REFERENCES locations(id),
        cost_cents  INTEGER,
        price_cents INTEGER,
        acquired_at TEXT NOT NULL,
        sold_at     TEXT,
        notes       TEXT
    );
    CREATE INDEX copies_book ON copies(book_id);
    CREATE INDEX copies_status ON copies(status);
    CREATE INDEX copies_location ON copies(location_id);

    CREATE TABLE sales (
        id          INTEGER PRIMARY KEY,
        copy_id     INTEGER NOT NULL REFERENCES copies(id),
        book_id     INTEGER NOT NULL REFERENCES books(id),
        price_cents INTEGER NOT NULL,
        cost_cents  INTEGER,
        channel     TEXT NOT NULL DEFAULT 'store',
        sold_at     TEXT NOT NULL,
        returned_at TEXT
    );
    CREATE INDEX sales_sold_at ON sales(sold_at);

    CREATE TABLE events (
        id      INTEGER PRIMARY KEY,
        at      TEXT NOT NULL,
        kind    TEXT NOT NULL,
        book_id INTEGER,
        copy_id INTEGER,
        detail  TEXT
    );
    CREATE INDEX events_book ON events(book_id);
    CREATE INDEX events_copy ON events(copy_id);

    CREATE TABLE scans (
        id          INTEGER PRIMARY KEY,
        source      TEXT NOT NULL,
        source_ref  TEXT,
        raw         TEXT,
        parsed      TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','review','accepted','rejected')),
        resolution  TEXT,
        candidates  TEXT,
        confidence  REAL,
        note        TEXT,
        book_id     INTEGER REFERENCES books(id) ON DELETE SET NULL,
        created_at  TEXT NOT NULL,
        resolved_at TEXT,
        UNIQUE (source, source_ref)
    );
    CREATE INDEX scans_status ON scans(status);

    CREATE TABLE lookup_cache (
        key        TEXT PRIMARY KEY,
        payload    TEXT NOT NULL,
        fetched_at TEXT NOT NULL
    );

    CREATE VIRTUAL TABLE books_fts USING fts5(
        title, subtitle, authors, publisher, subjects, tags, description, isbn,
        tokenize = 'unicode61 remove_diacritics 2'
    );
    """,
    # 2 — the editions a book's evidence points to (an inventory card's publisher, binding, date and
    # code against Open Library's editions). Probable, not certain: books.isbn13 changes only when a
    # person confirms one.
    """
    CREATE TABLE book_editions (
        book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        edition_key     TEXT NOT NULL,
        rank            INTEGER NOT NULL,
        score           REAL NOT NULL,
        probable        INTEGER NOT NULL DEFAULT 0,
        confirmed       INTEGER NOT NULL DEFAULT 0,
        isbn13          TEXT,
        isbn10          TEXT,
        title           TEXT,
        publisher       TEXT,
        published_year  INTEGER,
        physical_format TEXT,
        pages           INTEGER,
        series          TEXT,
        lc_class        TEXT,
        dewey           TEXT,
        cover_url       TEXT,
        evidence        TEXT,
        resolved_at     TEXT NOT NULL,
        PRIMARY KEY (book_id, edition_key)
    );
    CREATE INDEX book_editions_isbn ON book_editions(isbn13);
    """,
    # 3 — each book's embedding (a unit-length float32 vector) for search by meaning and related books.
    """
    CREATE TABLE book_embeddings (
        book_id     INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
        model       TEXT NOT NULL,
        dims        INTEGER NOT NULL,
        vector      BLOB NOT NULL,
        text_hash   TEXT NOT NULL,
        embedded_at TEXT NOT NULL
    );
    """,
    # 4 — text from inside the books: a book scanned page by page (ocrmd's cross-checked Markdown), its
    # pages with a full-text index kept in step by triggers, its chapters, what its copyright page says,
    # and an embedding per page for search by meaning and questions.
    """
    CREATE TABLE book_texts (
        id          INTEGER PRIMARY KEY,
        book_id     INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        source      TEXT NOT NULL,
        document    TEXT NOT NULL,
        meta        TEXT NOT NULL DEFAULT '{}',
        facts       TEXT NOT NULL DEFAULT '{}',
        pages       INTEGER NOT NULL DEFAULT 0,
        imported_at TEXT NOT NULL,
        UNIQUE (source, document)
    );
    CREATE INDEX book_texts_book ON book_texts(book_id);

    CREATE TABLE book_pages (
        id          INTEGER PRIMARY KEY,
        text_id     INTEGER NOT NULL REFERENCES book_texts(id) ON DELETE CASCADE,
        sequence    INTEGER NOT NULL,
        page_id     TEXT,
        page_label  TEXT,
        chapter     TEXT,
        section     TEXT,
        status      TEXT NOT NULL DEFAULT 'unverified',
        agreement   REAL,
        unresolved  INTEGER NOT NULL DEFAULT 0,
        role        TEXT,
        markdown    TEXT NOT NULL DEFAULT '',
        text        TEXT NOT NULL DEFAULT '',
        UNIQUE (text_id, sequence)
    );

    CREATE VIRTUAL TABLE book_pages_fts USING fts5(
        text, chapter, content = 'book_pages', content_rowid = 'id',
        tokenize = 'unicode61 remove_diacritics 2'
    );
    CREATE TRIGGER book_pages_ai AFTER INSERT ON book_pages BEGIN
        INSERT INTO book_pages_fts (rowid, text, chapter) VALUES (new.id, new.text, new.chapter);
    END;
    CREATE TRIGGER book_pages_ad AFTER DELETE ON book_pages BEGIN
        INSERT INTO book_pages_fts (book_pages_fts, rowid, text, chapter) VALUES ('delete', old.id, old.text, old.chapter);
    END;
    CREATE TRIGGER book_pages_au AFTER UPDATE ON book_pages BEGIN
        INSERT INTO book_pages_fts (book_pages_fts, rowid, text, chapter) VALUES ('delete', old.id, old.text, old.chapter);
        INSERT INTO book_pages_fts (rowid, text, chapter) VALUES (new.id, new.text, new.chapter);
    END;

    CREATE TABLE book_chapters (
        text_id        INTEGER NOT NULL REFERENCES book_texts(id) ON DELETE CASCADE,
        ordinal        INTEGER NOT NULL,
        title          TEXT NOT NULL,
        first_sequence INTEGER NOT NULL,
        last_sequence  INTEGER NOT NULL,
        first_label    TEXT,
        last_label     TEXT,
        pages          INTEGER NOT NULL,
        words          INTEGER NOT NULL,
        PRIMARY KEY (text_id, ordinal)
    );

    CREATE TABLE page_embeddings (
        page_row_id INTEGER PRIMARY KEY REFERENCES book_pages(id) ON DELETE CASCADE,
        model       TEXT NOT NULL,
        dims        INTEGER NOT NULL,
        vector      BLOB NOT NULL,
        text_hash   TEXT NOT NULL,
        embedded_at TEXT NOT NULL
    );
    """,
    # 5 — the open market: what copies are offered for, by ISBN (or, for a book with none, by title) and
    # source, kept as history; which ISBNs priced which book; and each book's estimated retail value.
    """
    CREATE TABLE market_quotes (
        id           INTEGER PRIMARY KEY,
        source       TEXT NOT NULL,
        isbn13       TEXT,
        book_id      INTEGER REFERENCES books(id) ON DELETE CASCADE,
        query        TEXT,
        found        INTEGER NOT NULL DEFAULT 0,
        used_cents   INTEGER,
        used_offers  INTEGER,
        new_cents    INTEGER,
        new_offers   INTEGER,
        market_cents INTEGER,
        low_cents    INTEGER,
        median_cents INTEGER,
        high_cents   INTEGER,
        listings     INTEGER,
        currency     TEXT NOT NULL DEFAULT 'USD',
        url          TEXT,
        raw          TEXT NOT NULL DEFAULT '{}',
        fetched_at   TEXT NOT NULL,
        CHECK (isbn13 IS NOT NULL OR book_id IS NOT NULL)
    );
    CREATE INDEX market_quotes_isbn ON market_quotes(isbn13, source, fetched_at);
    CREATE INDEX market_quotes_book ON market_quotes(book_id, source, fetched_at);

    CREATE TABLE market_isbns (
        book_id  INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
        isbn13   TEXT NOT NULL,
        relation TEXT NOT NULL,
        PRIMARY KEY (book_id, isbn13)
    );
    CREATE INDEX market_isbns_isbn ON market_isbns(isbn13);

    CREATE TABLE book_values (
        book_id     INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
        value_cents INTEGER NOT NULL,
        low_cents   INTEGER,
        high_cents  INTEGER,
        currency    TEXT NOT NULL DEFAULT 'USD',
        basis       TEXT NOT NULL CHECK (basis IN ('edition', 'work', 'title', 'similar')),
        confidence  TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
        points      INTEGER NOT NULL DEFAULT 0,
        offers      INTEGER NOT NULL DEFAULT 0,
        explanation TEXT NOT NULL,
        detail      TEXT NOT NULL DEFAULT '{}',
        computed_at TEXT NOT NULL
    );
    """,
    # 6 — a book's scans by book: every listed book counts its inventory cards, which without this read
    # every card scan in the shop.
    """
    CREATE INDEX scans_book ON scans(book_id, source);
    """,
    # 7 — second opinions and scarcity: a language model's reading of a card waiting in review and its
    # verdict on the candidates; how many editions Open Library knows of each book's work; and each
    # book's signs of being rare.
    """
    CREATE TABLE scan_rematches (
        id          INTEGER PRIMARY KEY,
        scan_id     INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
        model       TEXT NOT NULL,
        reading     TEXT NOT NULL DEFAULT '{}',
        choice      TEXT,
        confidence  TEXT CHECK (confidence IN ('high', 'medium', 'low')),
        reason      TEXT,
        decision    TEXT NOT NULL CHECK (decision IN ('accepted', 'suggested', 'none', 'failed')),
        at          TEXT NOT NULL
    );
    CREATE INDEX scan_rematches_scan ON scan_rematches(scan_id, at);
    ALTER TABLE books ADD COLUMN edition_count INTEGER;
    CREATE TABLE book_rarity (
        book_id     INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
        score       INTEGER NOT NULL,
        level       TEXT CHECK (level IN ('rare', 'scarce')),
        signals     TEXT NOT NULL DEFAULT '[]',
        asking_cents INTEGER,
        computed_at TEXT NOT NULL
    );
    """,
    # 8 — the shop's base price on every book, beside its estimated value, and the two added up: the total
    # (computed by SQLite, so a sum or a sort can never disagree with its parts).
    """
    ALTER TABLE book_values ADD COLUMN base_cents INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE book_values ADD COLUMN total_cents INTEGER GENERATED ALWAYS AS (value_cents + base_cents) VIRTUAL;
    """,
]


# -- building an old database ------------------------------------------------------------------------------
def old_database(path: Path, *, version: int = 8) -> sqlite3.Connection:
    """A file at ``version`` of the old schema, as the old app's ``migrate`` would have left it."""
    conn = sqlite3.connect(path)
    for script in MIGRATIONS[:version]:
        conn.executescript(script)
    conn.execute(f"PRAGMA user_version = {int(version)}")   # a PRAGMA takes no parameters; an int cannot inject
    conn.commit()
    return conn


def blob(values: list[float]) -> bytes:
    """An embedding as the old app stored it: float32s in the machine's order (little-endian on its machines)."""
    return array("f", values).tobytes()


def insert(conn: sqlite3.Connection, table: str, *rows: dict) -> None:
    for row in rows:
        columns = ", ".join(row)
        conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))


def fill_shop(conn: sqlite3.Connection) -> None:
    """A small shop with a row in every table, written as the old app wrote them: ids with gaps, ISO dates with
    and without a zone, 0/1 flags, JSON as text, '' where the app left a value empty, embeddings as blobs, a
    returned sale, a free copy and sales on several channels. Nothing in it should need a warning."""
    t = "2024-01-02T03:04:05Z"
    insert(conn, "books",
           dict(id=1, isbn13="9780141439587", isbn10="0141439580", title="Emma", subtitle="", sort_title="emma", publisher="Penguin Classics",
                published_year=1815, pages=474, language="eng", binding="paperback", description="A comedy of manners.",
                work_key="/works/OL1W", source="isbn", confidence=1.0, verified=1, created_at=t, updated_at=t, edition_count=1100),
           dict(id=2, title="The Waves", sort_title="waves", publisher="Hogarth Press", published_year=1931, source="card",
                confidence=0.91, verified=0, created_at="2024-01-03 10:00:00", updated_at="2024-01-03 10:00:00"),
           dict(id=7, title="Middlemarch", sort_title="middlemarch", published_year=1871, source="card", verified=0,
                created_at="2024-01-04", updated_at="2024-01-04"),
           dict(id=9, title="Moby-Dick", subtitle="or, The Whale", sort_title="moby-dick", published_year=1851, source="manual",
                verified=1, created_at=t, updated_at=t))
    insert(conn, "authors", dict(id=1, name="Jane Austen", sort_name="Austen, Jane"), dict(id=2, name="Virginia Woolf", sort_name="Woolf, Virginia"),
           dict(id=3, name="George Eliot", sort_name="Eliot, George"), dict(id=6, name="Herman Melville", sort_name="Melville, Herman"))
    insert(conn, "book_authors", *(dict(book_id=b, author_id=a, position=0) for b, a in ((1, 1), (2, 2), (7, 3), (9, 6))))
    insert(conn, "subjects", dict(id=1, name="Fiction"), dict(id=2, name="Love stories"), dict(id=3, name="Whaling"))
    insert(conn, "book_subjects", *(dict(book_id=b, subject_id=s) for b, s in ((1, 1), (1, 2), (9, 1), (9, 3))))
    insert(conn, "tags", dict(book_id=1, tag="signed"), dict(book_id=7, tag="book club"), dict(book_id=9, tag="sea stories"))
    insert(conn, "collections", dict(id=1, name="Staff Picks", description="What we press on friends", created_at=t))
    insert(conn, "collection_books", dict(collection_id=1, book_id=1, added_at=t), dict(collection_id=1, book_id=9, added_at=t))
    insert(conn, "locations", dict(id=1, path="Fiction", name="Fiction", created_at=t),
           dict(id=2, path="Fiction/British", name="British", parent_id=1, created_at=t),
           dict(id=5, path="Rare Books", name="Rare Books", created_at=t))
    copy = dict(acquired_at="2024-03-01T09:00:00Z", notes="")
    insert(conn, "copies",
           dict(copy, id=1, book_id=1, sku="000001-01", condition="very_good", status="sold", location_id=2, cost_cents=100, price_cents=450,
                sold_at="2024-03-05T15:00:00Z"),
           dict(copy, id=2, book_id=1, sku="000001-02", condition="good", status="in_stock", location_id=2, cost_cents=100, price_cents=400,
                notes="jacket torn"),
           dict(copy, id=3, book_id=2, sku="000002-01", condition="fine", status="in_stock", location_id=1, cost_cents=300, price_cents=1200),
           dict(copy, id=4, book_id=9, sku="000009-01", condition="fair", status="sold", location_id=5, price_cents=0,
                sold_at="2024-03-07T12:00:00Z"),
           dict(copy, id=5, book_id=7, sku="000007-01", condition="poor", status="withdrawn"),
           dict(copy, id=6, book_id=7, sku="000007-02", condition="new", status="reserved", price_cents=2500),
           dict(copy, id=7, book_id=9, sku="000009-02", condition="good", status="sold", location_id=5, cost_cents=800, price_cents=3000,
                sold_at="2024-03-09T08:30:00Z"),
           dict(copy, id=8, book_id=2, sku="000002-02", condition="good", status="sold", price_cents=999, sold_at="2024-03-10T11:00:00Z"))
    insert(conn, "sales",
           dict(id=1, copy_id=1, book_id=1, price_cents=450, cost_cents=100, channel="store", sold_at="2024-03-05T15:00:00Z"),
           dict(id=2, copy_id=3, book_id=2, price_cents=1200, cost_cents=300, channel="web", sold_at="2024-03-06T10:00:00Z",
                returned_at="2024-03-08T10:00:00Z"),
           dict(id=3, copy_id=4, book_id=9, price_cents=0, channel="store", sold_at="2024-03-07T12:00:00Z"),
           dict(id=4, copy_id=7, book_id=9, price_cents=3000, cost_cents=800, channel="ebay", sold_at="2024-03-09T08:30:00Z"),
           dict(id=5, copy_id=8, book_id=2, price_cents=999, channel="Etsy", sold_at="2024-03-10T11:00:00Z"))
    insert(conn, "events",
           dict(id=1, at=t, kind="book.added", book_id=1, detail='{"source": "isbn", "title": "Emma"}'),
           dict(id=2, at="2024-03-01T09:00:00Z", kind="copy.received", book_id=1, copy_id=1, detail='{"sku": "000001-01"}'),
           dict(id=3, at="2024-03-05T15:00:00Z", kind="copy.sold", book_id=1, copy_id=1, detail='{"price_cents": 450, "sale_id": 1}'),
           dict(id=5, at="2024-03-08T10:00:00Z", kind="copy.returned", book_id=2, copy_id=3, detail='{"sale_id": 2, "sku": "000002-01"}'),
           dict(id=8, at=t, kind="scan.accepted", book_id=1),
           dict(id=9, at=t, kind="book.tagged", book_id=7, detail=""))
    insert(conn, "scans",
           dict(id=1, source="card", source_ref="0001", raw='{"card": {"title": "EMMA"}}', parsed='{"authors": ["Jane Austen"], "title": "Emma"}',
                status="accepted", resolution="auto", candidates='[{"score": 0.97, "title": "Emma"}]', confidence=0.97, note="", book_id=1,
                created_at=t, resolved_at=t),
           dict(id=2, source="card", source_ref="0002", raw='"9780141439587"', parsed="{}", status="review", candidates="[]",
                note="two candidates", created_at=t),
           dict(id=3, source="isbn", parsed='{"isbn": "9780141439587"}', status="pending", created_at=t))
    insert(conn, "scan_rematches", dict(id=1, scan_id=2, model="qwen3:8b", reading='{"title": "Emma"}', choice="OL1W", confidence="high",
                                        reason="the card's title and author", decision="suggested", at=t))
    insert(conn, "lookup_cache", dict(key="openlibrary:isbn:9780141439587", payload='{"title": "Emma"}', fetched_at=t))
    insert(conn, "book_editions", dict(book_id=1, edition_key="/books/OL1M", rank=1, score=0.92, probable=1, confirmed=0, isbn13="9780141439587",
                                       isbn10="0141439580", title="Emma", publisher="Penguin", published_year=2003, physical_format="Paperback",
                                       pages=474, evidence='{"publisher": "match"}', resolved_at=t))
    insert(conn, "book_embeddings", dict(book_id=1, model="nomic-embed-text", dims=4, vector=blob([0.5, 0.5, 0.5, 0.5]), text_hash="h1", embedded_at=t),
           dict(book_id=2, model="nomic-embed-text", dims=3, vector=blob([0.25, -0.5, 0.125]), text_hash="h2", embedded_at=t))
    insert(conn, "book_texts", dict(id=1, book_id=1, source="ocrmd", document="emma-1815", meta='{"pages": 2}', facts='{"isbn": "9780141439587"}',
                                    pages=2, imported_at=t))
    insert(conn, "book_pages",
           dict(id=1, text_id=1, sequence=1, page_id="p1", page_label="1", chapter="Chapter I", status="verified", agreement=0.98,
                role="body", markdown="# Chapter I", text="Emma Woodhouse, handsome, clever, and rich"),
           dict(id=2, text_id=1, sequence=2, page_id="p2", page_label="2", chapter="Chapter I", text="with a comfortable home"))
    insert(conn, "book_chapters", dict(text_id=1, ordinal=1, title="Chapter I", first_sequence=1, last_sequence=2, first_label="1", last_label="2",
                                       pages=2, words=11))
    insert(conn, "page_embeddings", dict(page_row_id=1, model="nomic-embed-text", dims=2, vector=blob([0.6, 0.8]), text_hash="p1", embedded_at=t))
    insert(conn, "market_quotes",
           dict(id=1, source="betterworldbooks", isbn13="9780141439587", found=1, used_cents=450, used_offers=3, new_offers=0, currency="USD",
                url="https://example.org/q", raw='{"price": "4.50"}', fetched_at=t),
           dict(id=2, source="ebay", book_id=2, query="the waves woolf", found=0, raw="{}", fetched_at=t))
    insert(conn, "market_isbns", dict(book_id=1, isbn13="9780141439587", relation="self"))
    insert(conn, "book_values", dict(book_id=1, value_cents=450, low_cents=300, high_cents=600, basis="edition", confidence="high", points=3,
                                     offers=3, explanation="Three used offers for its edition.", detail='{"n": 3}', computed_at=t, base_cents=1984))
    insert(conn, "book_rarity", dict(book_id=9, score=12, level="scarce", signals='["few editions"]', asking_cents=5000, computed_at=t))
    conn.commit()


def shop_file(path: Path) -> Path:
    conn = old_database(path)
    fill_shop(conn)
    conn.close()
    return path
