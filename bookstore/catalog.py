"""The catalog: one row per book (an edition when its ISBN is known, else a work), its authors,
subjects and tags, the search index, and the duplicate finder.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from . import isbn as isbnlib
from .db import dumps, log_event, now, row_dict, transaction
from .models import Candidate
from .text import clean_title, fold, person_name, sort_name, sort_title

EDITABLE = (
    "title", "subtitle", "publisher", "published_year", "pages", "language", "binding",
    "description", "cover_url", "work_key", "isbn13", "isbn10", "verified", "edition_count",
)


class CatalogError(ValueError):
    """A catalog rule was broken (a duplicate ISBN, a missing title, a book still in stock)."""


def add_book(
    conn: sqlite3.Connection,
    *,
    title: str,
    authors: Iterable[str] = (),
    isbn: str | None = None,
    subtitle: str | None = None,
    publisher: str | None = None,
    published_year: int | None = None,
    pages: int | None = None,
    language: str | None = None,
    binding: str | None = None,
    description: str | None = None,
    cover_url: str | None = None,
    work_key: str | None = None,
    subjects: Iterable[str] = (),
    source: str = "manual",
    confidence: float | None = None,
    verified: bool = False,
) -> int:
    title = clean_title(title)
    if not title:
        raise CatalogError("a book needs a title")
    isbn13 = None
    if isbn:
        isbn13 = isbnlib.normalize(isbn)
        if not isbn13:
            raise CatalogError(f"not a valid ISBN: {isbn}")
        existing = conn.execute("SELECT id FROM books WHERE isbn13 = ?", (isbn13,)).fetchone()
        if existing:
            raise CatalogError(f"ISBN {isbn13} is already book {existing['id']}")
    stamp = now()
    with transaction(conn):
        cur = conn.execute(
            """INSERT INTO books (isbn13, isbn10, title, subtitle, sort_title, publisher, published_year, pages,
                   language, binding, description, cover_url, work_key, source, confidence, verified, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                isbn13, isbnlib.to_isbn10(isbn13) if isbn13 else None, title, subtitle or None, sort_title(title),
                publisher or None, published_year, pages, language, binding, description, cover_url, work_key,
                source, confidence, int(bool(verified)), stamp, stamp,
            ),
        )
        book_id = int(cur.lastrowid)
        set_authors(conn, book_id, authors)
        set_subjects(conn, book_id, subjects)
        log_event(conn, "book.added", book_id=book_id, source=source, isbn=isbn13, title=title)
        reindex(conn, book_id)
    return book_id


def find_existing(
    conn: sqlite3.Connection,
    *,
    isbn13: str | None = None,
    work_key: str | None = None,
    title: str | None = None,
    authors: Iterable[str] = (),
) -> int | None:
    """The book a new record would duplicate: same ISBN, else same work, else same title and first author."""
    if isbn13:
        row = conn.execute("SELECT id FROM books WHERE isbn13 = ?", (isbn13,)).fetchone()
        if row:
            return int(row["id"])
    if work_key:
        # Without an ISBN on the new record, the work stands for the book; with one, only an
        # ISBN-less row of the same work is the same book (another edition is a different one).
        sql = "SELECT id FROM books WHERE work_key = ?" + (" AND isbn13 IS NULL" if isbn13 else "") + " ORDER BY id LIMIT 1"
        row = conn.execute(sql, (work_key,)).fetchone()
        if row:
            return int(row["id"])
    if title and not isbn13:
        key = sort_title(title)
        first = fold(person_name(next(iter(authors), "")))
        for row in conn.execute("SELECT id FROM books WHERE sort_title = ? AND isbn13 IS NULL", (key,)):
            names = [fold(a) for a in authors_of(conn, row["id"])]
            if not first or not names or first in names:
                return int(row["id"])
    return None


def upsert_from_candidate(conn: sqlite3.Connection, cand: Candidate, *, binding: str | None = None,
                          separate: bool = False) -> tuple[int, bool]:
    """Catalog a provider's match: fill gaps in an existing book, or add it. Returns ``(book_id, created)``.

    ``separate`` keeps the match off another book of the same work: one volume of a set that Open Library
    records once is a book of its own. It still joins a book with the same title and author (the same volume).
    """
    isbn13 = isbnlib.normalize(cand.isbn13) if cand.isbn13 else None
    book_id = find_existing(conn, isbn13=isbn13, work_key=None if separate else cand.work_key, title=cand.title, authors=cand.authors)
    if book_id is None:
        return add_book(
            conn, title=cand.title, authors=cand.authors, isbn=isbn13, subtitle=cand.subtitle, publisher=cand.publisher,
            published_year=cand.year, pages=cand.pages, language=cand.language, binding=binding,
            description=cand.description, cover_url=cand.cover_url, work_key=cand.work_key, subjects=cand.subjects,
            source=cand.provider, confidence=round(cand.score, 3), verified=True,
        ), True
    book = get_book(conn, book_id)
    assert book is not None
    gaps: dict[str, Any] = {}
    for column, value in (
        ("subtitle", cand.subtitle), ("publisher", cand.publisher), ("published_year", cand.year), ("pages", cand.pages),
        ("language", cand.language), ("description", cand.description), ("cover_url", cand.cover_url),
        ("work_key", cand.work_key), ("binding", binding), ("isbn13", isbn13),
    ):
        if value and not book.get(column):
            gaps[column] = value
    if gaps:
        update_book(conn, book_id, **gaps)
    if cand.subjects and not book["subjects"]:
        with transaction(conn):
            set_subjects(conn, book_id, cand.subjects)
            reindex(conn, book_id)
    if not book["authors"] and cand.authors:
        with transaction(conn):
            set_authors(conn, book_id, cand.authors)
            reindex(conn, book_id)
    return book_id, False


def update_book(conn: sqlite3.Connection, book_id: int, **fields: Any) -> dict[str, Any]:
    unknown = set(fields) - set(EDITABLE) - {"authors", "subjects"}
    if unknown:
        raise CatalogError(f"cannot edit: {', '.join(sorted(unknown))}")
    if get_book(conn, book_id) is None:
        raise CatalogError(f"no book {book_id}")
    authors = fields.pop("authors", None)
    subjects = fields.pop("subjects", None)
    if "isbn13" in fields and fields["isbn13"]:
        isbn13 = isbnlib.normalize(fields["isbn13"])
        if not isbn13:
            raise CatalogError(f"not a valid ISBN: {fields['isbn13']}")
        clash = conn.execute("SELECT id FROM books WHERE isbn13 = ? AND id != ?", (isbn13, book_id)).fetchone()
        if clash:
            raise CatalogError(f"ISBN {isbn13} is already book {clash['id']}")
        fields["isbn13"], fields["isbn10"] = isbn13, isbnlib.to_isbn10(isbn13)
    if "title" in fields:
        fields["title"] = clean_title(fields["title"])
        if not fields["title"]:
            raise CatalogError("a book needs a title")
        fields["sort_title"] = sort_title(fields["title"])
    if "verified" in fields:
        fields["verified"] = int(bool(fields["verified"]))
    with transaction(conn):
        if fields:
            assignments = ", ".join(f"{column} = ?" for column in fields)
            conn.execute(f"UPDATE books SET {assignments}, updated_at = ? WHERE id = ?", (*fields.values(), now(), book_id))
        if authors is not None:
            set_authors(conn, book_id, authors)
        if subjects is not None:
            set_subjects(conn, book_id, subjects)
        log_event(conn, "book.updated", book_id=book_id, fields=sorted(fields) + (["authors"] if authors is not None else []) + (["subjects"] if subjects is not None else []))
        reindex(conn, book_id)
    book = get_book(conn, book_id)
    assert book is not None
    return book


def delete_book(conn: sqlite3.Connection, book_id: int) -> None:
    if conn.execute("SELECT 1 FROM copies WHERE book_id = ?", (book_id,)).fetchone():
        raise CatalogError(f"book {book_id} has copies; withdraw or merge them first")
    with transaction(conn):
        conn.execute("DELETE FROM books_fts WHERE rowid = ?", (book_id,))
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
        log_event(conn, "book.deleted", book_id=book_id)


def set_authors(conn: sqlite3.Connection, book_id: int, names: Iterable[str]) -> None:
    conn.execute("DELETE FROM book_authors WHERE book_id = ?", (book_id,))
    seen: set[str] = set()
    for position, raw in enumerate(names):
        name = person_name(raw)
        if not name or fold(name) in seen:
            continue
        seen.add(fold(name))
        conn.execute("INSERT OR IGNORE INTO authors (name, sort_name) VALUES (?, ?)", (name, sort_name(name)))
        author_id = conn.execute("SELECT id FROM authors WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT OR IGNORE INTO book_authors (book_id, author_id, position) VALUES (?, ?, ?)", (book_id, author_id, position))


def set_subjects(conn: sqlite3.Connection, book_id: int, names: Iterable[str]) -> None:
    conn.execute("DELETE FROM book_subjects WHERE book_id = ?", (book_id,))
    for raw in list(names)[:40]:
        name = " ".join(str(raw).split()).strip()
        if not name:
            continue
        conn.execute("INSERT OR IGNORE INTO subjects (name) VALUES (?)", (name,))
        subject_id = conn.execute("SELECT id FROM subjects WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT OR IGNORE INTO book_subjects (book_id, subject_id) VALUES (?, ?)", (book_id, subject_id))


def authors_of(conn: sqlite3.Connection, book_id: int) -> list[str]:
    return [r["name"] for r in conn.execute(
        "SELECT a.name FROM book_authors ba JOIN authors a ON a.id = ba.author_id WHERE ba.book_id = ? ORDER BY ba.position", (book_id,))]


def subjects_of(conn: sqlite3.Connection, book_id: int) -> list[str]:
    return [r["name"] for r in conn.execute(
        "SELECT s.name FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id WHERE bs.book_id = ? ORDER BY s.name", (book_id,))]


def tags_of(conn: sqlite3.Connection, book_id: int) -> list[str]:
    return [r["tag"] for r in conn.execute("SELECT tag FROM tags WHERE book_id = ? ORDER BY tag", (book_id,))]


def get_book(conn: sqlite3.Connection, book_id: int) -> dict[str, Any] | None:
    book = row_dict(conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone())
    if book is None:
        return None
    book["verified"] = bool(book["verified"])
    book["authors"] = authors_of(conn, book_id)
    book["subjects"] = subjects_of(conn, book_id)
    book["tags"] = tags_of(conn, book_id)
    book["collections"] = [r["name"] for r in conn.execute(
        "SELECT c.name FROM collection_books cb JOIN collections c ON c.id = cb.collection_id WHERE cb.book_id = ? ORDER BY c.name", (book_id,))]
    stock = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM copies WHERE book_id = ? GROUP BY status", (book_id,))}
    book["stock"] = {status: stock.get(status, 0) for status in ("in_stock", "reserved", "sold", "withdrawn")}
    return book


def list_books(conn: sqlite3.Connection, *, after_id: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id FROM books WHERE id > ? ORDER BY id LIMIT ?", (after_id, limit)).fetchall()
    return [b for b in (get_book(conn, r["id"]) for r in rows) if b]


def reindex(conn: sqlite3.Connection, book_id: int) -> None:
    """Rewrite one book's row in the full-text index (or drop it when the book is gone)."""
    conn.execute("DELETE FROM books_fts WHERE rowid = ?", (book_id,))
    row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if row is None:
        return
    conn.execute(
        "INSERT INTO books_fts (rowid, title, subtitle, authors, publisher, subjects, tags, description, isbn) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            book_id, row["title"], row["subtitle"] or "", " ; ".join(authors_of(conn, book_id)), row["publisher"] or "",
            " ; ".join(subjects_of(conn, book_id)), " ".join(tags_of(conn, book_id)), row["description"] or "",
            " ".join(x for x in (row["isbn13"], row["isbn10"]) if x),
        ),
    )


def reindex_all(conn: sqlite3.Connection) -> int:
    with transaction(conn):
        conn.execute("DELETE FROM books_fts")
        ids = [r["id"] for r in conn.execute("SELECT id FROM books")]
        for book_id in ids:
            reindex(conn, book_id)
    return len(ids)


def duplicates(conn: sqlite3.Connection) -> list[list[dict[str, Any]]]:
    """Groups of books that are probably the same: one work, or one title by one first author."""
    groups: dict[tuple[str, str], list[int]] = {}
    for row in conn.execute("SELECT id, work_key, sort_title FROM books ORDER BY id"):
        first = (authors_of(conn, row["id"]) or [""])[0]
        keys = [("title", f"{row['sort_title']}|{fold(first)}")]
        if row["work_key"]:
            keys.append(("work", row["work_key"]))
        for key in keys:
            groups.setdefault(key, []).append(row["id"])
    seen: set[tuple[int, ...]] = set()
    out = []
    for ids in groups.values():
        unique = tuple(sorted(set(ids)))
        if len(unique) > 1 and unique not in seen:
            seen.add(unique)
            out.append([b for b in (get_book(conn, i) for i in unique) if b])
    return out


def merge_books(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> dict[str, Any]:
    """Fold ``drop_id`` into ``keep_id``: copies, sales, scans, text from inside the book, market prices
    found by its title, tags and collections move; empty fields fill."""
    if keep_id == drop_id:
        raise CatalogError("cannot merge a book into itself")
    keep, drop = get_book(conn, keep_id), get_book(conn, drop_id)
    if keep is None or drop is None:
        raise CatalogError("both books must exist")
    with transaction(conn):
        for table in ("copies", "sales", "scans", "book_texts", "market_quotes"):
            conn.execute(f"UPDATE {table} SET book_id = ? WHERE book_id = ?", (keep_id, drop_id))
        conn.execute("UPDATE OR IGNORE tags SET book_id = ? WHERE book_id = ?", (keep_id, drop_id))
        conn.execute("UPDATE OR IGNORE collection_books SET book_id = ? WHERE book_id = ?", (keep_id, drop_id))
        fills = {c: drop[c] for c in ("subtitle", "publisher", "published_year", "pages", "language", "binding", "description", "cover_url", "work_key")
                 if drop.get(c) and not keep.get(c)}
        isbn_moves = not keep["isbn13"] and drop["isbn13"]
        conn.execute("DELETE FROM books_fts WHERE rowid = ?", (drop_id,))
        conn.execute("DELETE FROM books WHERE id = ?", (drop_id,))
        if isbn_moves:
            fills["isbn13"] = drop["isbn13"]
        if fills:
            update_book(conn, keep_id, **fills)
        if not keep["authors"] and drop["authors"]:
            set_authors(conn, keep_id, drop["authors"])
        if not keep["subjects"] and drop["subjects"]:
            set_subjects(conn, keep_id, drop["subjects"])
        log_event(conn, "book.merged", book_id=keep_id, merged=drop_id)
        reindex(conn, keep_id)
    merged = get_book(conn, keep_id)
    assert merged is not None
    return merged


def as_candidate_dict(book: dict[str, Any]) -> str | None:
    return dumps({k: book.get(k) for k in ("title", "authors", "isbn13")})
