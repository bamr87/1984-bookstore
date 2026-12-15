"""Bringing records in: spreadsheets and the 2023 legacy data. (Spreadsheets out are in the exports.)

CSV imports become scans, so they are matched and reviewed like anything scanned. Each row is read into
an ``Observation`` or the error that stopped it, so one bad row never stops an import.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterator

from ..core import isbn as isbnlib
from ..core.money import parse as parse_money
from ..core.records import BINDINGS, CARD_YEARS, CONDITIONS, Observation
from ..core.text import fold
from ..scan.card import BINDINGS as BINDING_WORDS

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
FIELDS = tuple(sorted(set(ALIASES.values())))


def _key(header: str) -> str:
    return "_".join(header.strip().lower().replace("-", " ").split())


def binding(text: str | None) -> str | None:
    """A binding as the catalog records it (``paperback``, ``hardcover`` ...), read from a spreadsheet's or a
    card's word for it ("paper", "cloth", "Trade Paperback"); None when it is not one."""
    if not text:
        return None
    folded = fold(text)
    if folded in BINDING_WORDS:
        return BINDING_WORDS[folded]
    snake = "_".join(folded.replace("-", " ").split())
    return snake if snake in BINDINGS else None


def condition(text: str | None) -> str | None:
    """A copy's condition as inventory names it ("Very Good" is ``very_good``); ValueError for one it does not know,
    so a typo is reported where it was typed, not when the scan is accepted."""
    if text is None or not text.strip():
        return None
    value = text.strip().lower().replace(" ", "_").replace("-", "_")
    if value not in CONDITIONS:
        raise ValueError(f"condition must be one of: {', '.join(CONDITIONS)}")
    return value


def rows_to_observations(rows: Iterator[dict[str, str]], *, source: str, ref_prefix: str, mapping: dict[str, str] | None = None,
                         receive: bool = False) -> Iterator[tuple[int, Observation | Exception]]:
    """Each CSV row as an Observation (or the error that stopped it). Row numbers count the header as 1."""
    unknown = sorted(set((mapping or {}).values()) - set(FIELDS))
    if unknown:
        raise ValueError(f"--map names unknown fields: {', '.join(unknown)} (known: {' '.join(FIELDS)})")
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
            if quantity is not None and not 0 <= quantity <= 500:
                raise ValueError(f"quantity must be between 0 and 500, not {quantity}")
            year = int(fields["year"][:4]) if fields.get("year", "")[:4].isdigit() else None
            notes = [fields["notes"]] if fields.get("notes") else []
            bound = binding(fields.get("binding"))
            if fields.get("binding") and bound is None:
                notes.append(f"binding {fields['binding']}")   # kept as written, not as the catalog's binding
            obs = Observation(
                source=source,
                source_ref=f"{ref_prefix}:{fields.get('ref') or number}",
                isbn=isbn,
                title=fields.get("title"),
                authors=[a.strip() for a in fields.get("authors", "").split(";") if a.strip()],
                publisher=fields.get("publisher"),
                binding=bound,
                section=fields.get("section"),
                year=year,
                price_cents=parse_money(fields.get("price")),
                cost_cents=parse_money(fields.get("cost")),
                quantity=quantity,
                receive=(quantity or 1) if receive else 0,
                condition=condition(fields.get("condition")),
                location=fields.get("location"),
                notes=notes,
                raw={k if k is not None else "_extra": v for k, v in row.items()},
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
                raw={k if k is not None else "_extra": v for k, v in row.items()},
            )
            if not (obs.title or obs.authors):
                raise ValueError("row has neither title nor author")
            yield number, obs
        except ValueError as exc:
            yield number, exc
