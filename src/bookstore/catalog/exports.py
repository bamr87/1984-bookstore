"""Exports: the catalog and the copies as plain CSV a spreadsheet opens (``bookstore export``, and
``/api/v1/exports/books.csv`` and ``copies.csv``). Money is written as decimal text ("3.50"), datetimes as
ISO-8601 UTC, yes/no for flags, and several values in one cell are separated by "; "."""

from __future__ import annotations

import csv
from typing import IO, Any

from django.db import connection

from ..core.audit import iso

BOOK_FIELDS = ["id", "isbn13", "isbn10", "title", "subtitle", "authors", "publisher", "published_year", "pages", "language",
               "binding", "subjects", "tags", "in_stock", "verified", "source", "work_key", "cover_url",
               "estimated_value", "value_basis", "value_confidence", "base_price", "total", "rarity", "rarity_score"]
COPY_FIELDS = ["sku", "book_id", "isbn13", "title", "authors", "condition", "status", "location", "price", "cost", "acquired_at", "sold_at", "notes",
               "condition_notes", "jacket_condition", "first_edition", "signed", "weight_grams"]

_AUTHORS = ("(SELECT string_agg(a.name, '; ' ORDER BY ba.position, ba.id) FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
            "WHERE ba.book_id = b.id)")
_BOOKS = f"""
SELECT b.id, b.isbn13, b.isbn10, b.title, b.subtitle, b.publisher, b.published_year, b.pages, b.language, b.binding, b.verified,
       b.source, b.work_key, b.cover_url, {_AUTHORS} AS authors,
       (SELECT string_agg(s.name, '; ' ORDER BY LOWER(s.name), s.name) FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id
          WHERE bs.book_id = b.id) AS subjects,
       (SELECT string_agg(t.tag, '; ' ORDER BY LOWER(t.tag), t.tag) FROM tags t WHERE t.book_id = b.id) AS tags,
       (SELECT COUNT(*) FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock') AS in_stock,
       v.value_cents, v.basis AS value_basis, v.confidence AS value_confidence, v.base_cents, v.total_cents,
       r.level AS rarity, r.score AS rarity_score
FROM books b LEFT JOIN book_values v ON v.book_id = b.id LEFT JOIN book_rarity r ON r.book_id = b.id
ORDER BY b.sort_title, b.id
"""
_COPIES = f"""
SELECT c.sku, c.book_id, b.isbn13, b.title, {_AUTHORS} AS authors, c.condition, c.status, l.path AS location, c.price_cents, c.cost_cents,
       c.acquired_at, c.sold_at, c.notes, c.condition_notes, c.jacket_condition, c.first_edition, c.signed, c.weight_grams
FROM copies c JOIN books b ON b.id = c.book_id LEFT JOIN locations l ON l.id = c.location_id
{{where}} ORDER BY c.sku
"""


def _cents(value: int | None) -> str:
    return "" if value is None else f"{value / 100:.2f}"


def _yes(value: Any) -> str:
    return "yes" if value else "no"


def _rows(sql: str, params: list[Any]):
    with connection.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        while batch := cur.fetchmany(500):
            for row in batch:
                yield dict(zip(names, row, strict=True))


def export_books(handle: IO[str]) -> int:
    """Every book, by title: its details, stock, estimated value and signs of rarity. Returns the count."""
    writer = csv.DictWriter(handle, fieldnames=BOOK_FIELDS)
    writer.writeheader()
    count = 0
    for row in _rows(_BOOKS, []):
        record: dict[str, Any] = {k: row[k] for k in BOOK_FIELDS if k in row}
        record["verified"] = _yes(row["verified"])
        record["estimated_value"] = _cents(row["value_cents"])
        record["base_price"] = _cents(row["base_cents"])
        record["total"] = _cents(row["total_cents"])
        writer.writerow(record)
        count += 1
    return count


def export_copies(handle: IO[str], *, status: str | None = None) -> int:
    """Every copy (or those with one ``status``), by SKU. Returns the count."""
    writer = csv.DictWriter(handle, fieldnames=COPY_FIELDS)
    writer.writeheader()
    count = 0
    for row in _rows(_COPIES.format(where="WHERE c.status = %s" if status else ""), [status] if status else []):
        writer.writerow({
            "sku": row["sku"], "book_id": row["book_id"], "isbn13": row["isbn13"] or "", "title": row["title"],
            "authors": row["authors"] or "", "condition": row["condition"], "status": row["status"], "location": row["location"] or "",
            "price": _cents(row["price_cents"]), "cost": _cents(row["cost_cents"]), "acquired_at": iso(row["acquired_at"]) or "",
            "sold_at": iso(row["sold_at"]) or "", "notes": row["notes"] or "", "condition_notes": row["condition_notes"] or "",
            "jacket_condition": row["jacket_condition"] or "", "first_edition": _yes(row["first_edition"]), "signed": _yes(row["signed"]),
            "weight_grams": row["weight_grams"],
        })
        count += 1
    return count
