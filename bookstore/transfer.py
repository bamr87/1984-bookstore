"""Import and export: spreadsheets in, spreadsheets out, and the 2023 legacy data.

CSV imports become scans (so they are matched and reviewed like anything scanned); exports are
plain CSV a spreadsheet opens.
"""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path
from typing import IO, Any, Iterator

from . import isbn as isbnlib
from .catalog import authors_of, subjects_of, tags_of
from .models import CARD_YEARS, Observation
from .money import parse as parse_money

# Column names people use, folded to the Observation field they mean.
ALIASES = {
    "isbn": "isbn", "isbn13": "isbn", "isbn_13": "isbn", "isbn10": "isbn", "ean": "isbn", "barcode": "isbn",
    "title": "title", "book": "title", "book_title": "title", "name": "title",
    "author": "authors", "authors": "authors", "book_author": "authors", "writer": "authors",
    "publisher": "publisher", "year": "year", "published": "year", "binding": "binding", "format": "binding",
    "price": "price", "retail": "price", "cost": "cost", "paid": "cost", "quantity": "quantity", "qty": "quantity",
    "count": "quantity", "condition": "condition", "location": "location", "shelf": "location", "section": "section",
    "notes": "notes", "note": "notes", "id": "ref", "sku": "ref", "ref": "ref",
}


def _key(header: str) -> str:
    return "_".join(header.strip().lower().replace("-", " ").split())


def rows_to_observations(rows: Iterator[dict[str, str]], *, source: str, ref_prefix: str, mapping: dict[str, str] | None = None, receive: bool = False) -> Iterator[tuple[int, Observation | Exception]]:
    """Each CSV row as an Observation (or the error that stopped it). Row numbers count the header as 1."""
    for number, row in enumerate(rows, start=2):
        try:
            fields: dict[str, str] = {}
            for header, value in row.items():
                if header is None or value is None:
                    continue
                target = (mapping or {}).get(header) or ALIASES.get(_key(header))
                if target and value.strip() and target not in fields:
                    fields[target] = value.strip()
            raw_isbn = fields.get("isbn")
            isbn = isbnlib.normalize(raw_isbn) if raw_isbn else None
            if raw_isbn and not isbn:
                raise ValueError(f"not a valid ISBN: {raw_isbn}")
            quantity = int(fields["quantity"]) if fields.get("quantity") else None
            year = int(fields["year"][:4]) if fields.get("year", "")[:4].isdigit() else None
            obs = Observation(
                source=source,
                source_ref=f"{ref_prefix}:{fields.get('ref') or number}",
                isbn=isbn,
                title=fields.get("title"),
                authors=[a.strip() for a in fields.get("authors", "").split(";") if a.strip()],
                publisher=fields.get("publisher"),
                binding=fields.get("binding"),
                section=fields.get("section"),
                year=year,
                price_cents=parse_money(fields.get("price")),
                cost_cents=parse_money(fields.get("cost")),
                quantity=quantity,
                receive=(quantity or 1) if receive else 0,
                condition=fields.get("condition"),
                location=fields.get("location"),
                notes=[fields["notes"]] if fields.get("notes") else [],
                raw=dict(row),
            )
            yield number, obs
        except ValueError as exc:
            yield number, exc


def read_csv(path: str | Path) -> Iterator[dict[str, str]]:
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as handle:
        yield from csv.DictReader(handle)


def legacy_observations(path: str | Path) -> Iterator[tuple[int, Observation | Exception]]:
    """``legacy/verified_output.csv`` (2023): one row per scanned card.

    Its ``title``/``author`` came from Document AI entities and are often cut short or swapped; its
    ``isbn`` was the first edition of the first search hit, so it is kept only as a hint to verify,
    never as the book's ISBN. ``title_verified``/``author_verified`` are kept in the raw record.
    """
    for number, row in enumerate(read_csv(path), start=2):
        try:
            ref = (row.get("JSON_file") or f"row-{number}").strip()
            hint = isbnlib.normalize(row.get("isbn")) if row.get("isbn") and "not found" not in row["isbn"].lower() else None
            author = (row.get("author") or "").strip()
            obs = Observation(
                source="legacy",
                source_ref=ref,
                isbn_hint=hint,
                published_by=CARD_YEARS[1],   # the 2023 reading of the 1978-84 inventory cards
                title=(row.get("title") or "").strip() or None,
                authors=[author] if author else [],
                raw=dict(row),
            )
            if not (obs.title or obs.authors):
                raise ValueError("row has neither title nor author")
            yield number, obs
        except ValueError as exc:
            yield number, exc


BOOK_FIELDS = ["id", "isbn13", "isbn10", "title", "subtitle", "authors", "publisher", "published_year", "pages", "language",
               "binding", "subjects", "tags", "in_stock", "verified", "source", "work_key", "cover_url",
               "estimated_value", "value_basis", "value_confidence", "base_price", "total", "rarity", "rarity_score"]
COPY_FIELDS = ["sku", "book_id", "isbn13", "title", "authors", "condition", "status", "location", "price", "cost", "acquired_at", "sold_at", "notes"]


def _cents(value: int | None) -> str:
    return "" if value is None else f"{value / 100:.2f}"


def export_books(conn: sqlite3.Connection, handle: IO[str]) -> int:
    writer = csv.DictWriter(handle, fieldnames=BOOK_FIELDS)
    writer.writeheader()
    count = 0
    for row in conn.execute("SELECT b.*, (SELECT COUNT(*) FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock') AS in_stock, "
                            "v.value_cents, v.basis AS value_basis, v.confidence AS value_confidence, v.base_cents, v.total_cents, "
                            "r.level AS rarity, r.score AS rarity_score "
                            "FROM books b LEFT JOIN book_values v ON v.book_id = b.id LEFT JOIN book_rarity r ON r.book_id = b.id "
                            "ORDER BY b.sort_title"):
        record: dict[str, Any] = {k: row[k] for k in BOOK_FIELDS if k in row.keys()}
        record["authors"] = "; ".join(authors_of(conn, row["id"]))
        record["subjects"] = "; ".join(subjects_of(conn, row["id"]))
        record["tags"] = "; ".join(tags_of(conn, row["id"]))
        record["verified"] = "yes" if row["verified"] else "no"
        record["estimated_value"] = _cents(row["value_cents"])
        record["base_price"] = _cents(row["base_cents"])
        record["total"] = _cents(row["total_cents"])
        writer.writerow(record)
        count += 1
    return count


def export_copies(conn: sqlite3.Connection, handle: IO[str], *, status: str | None = None) -> int:
    writer = csv.DictWriter(handle, fieldnames=COPY_FIELDS)
    writer.writeheader()
    sql = """SELECT c.*, b.isbn13, b.title, l.path AS location FROM copies c JOIN books b ON b.id = c.book_id
             LEFT JOIN locations l ON l.id = c.location_id""" + (" WHERE c.status = ?" if status else "") + " ORDER BY c.sku"
    count = 0
    for row in conn.execute(sql, (status,) if status else ()):
        writer.writerow({
            "sku": row["sku"], "book_id": row["book_id"], "isbn13": row["isbn13"] or "", "title": row["title"],
            "authors": "; ".join(authors_of(conn, row["book_id"])), "condition": row["condition"], "status": row["status"],
            "location": row["location"] or "", "price": _cents(row["price_cents"]), "cost": _cents(row["cost_cents"]),
            "acquired_at": row["acquired_at"], "sold_at": row["sold_at"] or "", "notes": row["notes"] or "",
        })
        count += 1
    return count
