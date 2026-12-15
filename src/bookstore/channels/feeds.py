"""Inventory files for marketplaces without a listing API: tab-delimited text and UIEE.

**Tab-delimited.** Biblio has no fixed layout: it reads a seller's header line once and builds a filter for
it (a first upload, or a changed layout, takes about a day). The columns below are the ones its help pages
recommend. A row with quantity 0 (status ``D``) removes the listing when the file is merged by SKU.

**UIEE** (the Universal Information Exchange Environment, the booksellers' common format, v2.44): a record is
``TT|value`` lines ending with a blank line; ``UR`` (the record number) comes first, ``TI`` second, ``PR``
before the four listing codes ``XA XB XC XD`` that must end it. ``UR`` allows 15 characters of A-Z, 0-9 and
``_``, so a SKU's hyphens become underscores (``uiee_id``); an import maps them back. ``XB|1`` lists a record,
``XB|2`` removes it (sold).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .content import Item, cut

TSV_COLUMNS = ("SKU", "Status", "Author", "Title", "Subtitle", "Publisher", "Publication Date", "Edition", "ISBN", "Binding", "Condition",
               "Jacket Condition", "DJ", "Signed", "First Edition", "Description", "Keywords", "Language", "Pages", "Weight", "Quantity",
               "Price", "Image URL")


@dataclass(frozen=True)
class Row:
    item: Item
    quantity: int = 1      # 0 removes the listing


def _cell(value: object) -> str:
    """A value on one line, without the tab that would shift every column after it."""
    if value is None:
        return ""
    return " ".join(str(value).replace("\t", " ").split())


def tsv(rows: Iterable[Row]) -> str:
    lines = ["\t".join(TSV_COLUMNS)]
    for row in rows:
        i, listed = row.item, row.quantity > 0
        lines.append("\t".join(_cell(v) for v in (
            i.sku, "A" if listed else "D", i.author_line, i.title, i.subtitle, i.publisher, i.year, "First Edition" if i.first_edition else "",
            i.isbn13 or i.isbn10, i.binding_label, i.condition_label, i.jacket_label, "Yes" if i.jacket_condition else "No",
            "Yes" if i.signed else "No", "Yes" if i.first_edition else "No", " ".join(i.points[1:]) or i.condition_label,
            ", ".join(i.subjects), i.language, i.pages, i.weight_grams, row.quantity, i.price, i.image_urls[0] if i.image_urls else "",
        )))
    return "\n".join(lines) + "\n"


def uiee_id(sku: str) -> str:
    """A SKU as a UIEE record number: upper case, hyphens as underscores, at most 15 characters."""
    value = re.sub(r"[^A-Z0-9_]", "_", sku.upper())
    if len(value) > 15:
        raise ValueError(f"SKU {sku} is longer than UIEE's 15 characters")
    return value


def _lines(token: str, value: object, limit: int) -> list[str]:
    """A field as ``TT|value`` lines of about 70 characters; the same token on following lines continues it."""
    text = _cell(value).replace("|", "/")
    if not text:
        return []
    text = text[:limit]
    out, current = [], ""
    for word in text.split(" "):
        if current and len(current) + 1 + len(word) > 70:
            out.append(f"{token}|{current}")
            current = word
        else:
            current = f"{current} {word}" if current else word
    out.append(f"{token}|{current}")
    return out


def uiee_record(row: Row) -> str:
    i = row.item
    listed = row.quantity > 0
    lines = [f"UR|{uiee_id(i.sku)}", *_lines("TI", i.title + (f": {i.subtitle}" if i.subtitle else ""), 128)]
    if listed:
        lines += _lines("AA", "; ".join(i.authors), 128)
        lines += _lines("PU", i.publisher, 28)
        lines += _lines("DP", i.year, 15)
        lines += _lines("ED", ", ".join(e for e in ("First Edition" if i.first_edition else "", "Signed" if i.signed else "") if e), 14)
        lines += _lines("BD", i.binding_label, 14)
        lines += _lines("CN", i.condition_label, 64)
        lines += _lines("JK", f"{i.jacket_label} dj" if i.jacket_label else "", 14)
        lines += _lines("NT", " ".join(i.points[1:]), 16384)
        for subject in i.subjects[:5]:
            lines += _lines("KE", cut(subject, 19), 19)
        lines += _lines("BN", i.isbn13, 13)
        lines += _lines("LG", i.language, 3)
        lines += _lines("PG", i.pages, 7)
        if i.weight_grams:
            lines += _lines("WT", f"{i.weight_grams / 28.3495:.1f}", 7)   # ounces
        lines += [f"IM|{url}" for url in i.image_urls[:1]]
    lines += [f"CO|{row.quantity}", f"PR|{i.price}", "XA|4", f"XB|{1 if listed else 2}", "XC|BO", "XD|S"]
    return "\r\n".join(lines) + "\r\n\r\n"


def uiee(rows: Iterable[Row]) -> str:
    return "".join(uiee_record(row) for row in rows)


def sku_from_feed(text: str) -> list[str]:
    """The SKUs an id on a marketplace may stand for: as sent, and with a UIEE record number's underscores
    back as hyphens."""
    text = (text or "").strip()
    found = [text]
    if "_" in text:
        found.append(text.replace("_", "-"))
    return found
