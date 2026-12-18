"""What a buyer sees about a copy, built once for every channel: the book's facts and the copy's own
(condition, jacket, notes, first edition, signed, weight, price). The shop's private ``notes`` never leave.

``unlistable(copy)`` is the one rule for what may be listed anywhere: a copy on the shelf (``in_stock`` and
not held for an order), with a price, of a catalogued book (a title, and an author or an ISBN). Anything else,
reserved, sold or withdrawn, is ended at once on every channel.
"""

from __future__ import annotations

import hashlib
import html
import json
from dataclasses import asdict, dataclass

from ..conf import current
from ..inventory.models import Condition, Copy, Status

CONDITION_LABEL = dict(Condition.choices)
BINDING_LABEL = {"paperback": "Paperback", "hardcover": "Hardcover", "mass_market": "Mass market paperback",
                 "trade_paperback": "Trade paperback", "library_binding": "Library binding", "board": "Board book",
                 "spiral": "Spiral bound", "other": ""}


@dataclass(frozen=True)
class Item:
    sku: str
    title: str
    subtitle: str | None
    authors: tuple[str, ...]
    publisher: str | None
    year: int | None
    isbn13: str | None
    isbn10: str | None
    binding: str | None
    language: str | None
    pages: int | None
    book_description: str | None
    cover_url: str | None
    subjects: tuple[str, ...]
    condition: str
    jacket_condition: str | None
    condition_notes: str | None
    first_edition: bool
    signed: bool
    weight_grams: int | None
    price_cents: int
    currency: str

    # -- derived text ---------------------------------------------------------------------------------
    @property
    def author_line(self) -> str:
        return ", ".join(self.authors)

    @property
    def binding_label(self) -> str:
        return BINDING_LABEL.get(self.binding or "", (self.binding or "").replace("_", " ").capitalize())

    @property
    def condition_label(self) -> str:
        return CONDITION_LABEL.get(self.condition, self.condition)

    @property
    def jacket_label(self) -> str | None:
        return CONDITION_LABEL.get(self.jacket_condition) if self.jacket_condition else None

    @property
    def price(self) -> str:
        """The price as providers want it: ``"12.50"``."""
        return f"{self.price_cents // 100}.{self.price_cents % 100:02d}"

    @property
    def image_urls(self) -> list[str]:
        """Pictures a marketplace can fetch itself: https only (eBay refuses others)."""
        return [self.cover_url] if self.cover_url and self.cover_url.startswith("https://") else []

    @property
    def points(self) -> list[str]:
        """The copy's facts a buyer weighs, one per line: condition, jacket, edition, signature."""
        lines = [f"Condition: {self.condition_label}"]
        if self.jacket_label:
            lines.append(f"Dust jacket: {self.jacket_label}")
        if self.first_edition:
            lines.append("First edition")
        if self.signed:
            lines.append("Signed")
        if self.condition_notes:
            lines.append(self.condition_notes.strip())
        return lines

    def headline(self, limit: int = 255) -> str:
        """``Title: Subtitle by Author (Publisher, 1949) Hardcover, First edition, Signed``, cut at a word
        boundary to ``limit`` characters."""
        text = self.title + (f": {self.subtitle}" if self.subtitle else "")
        if self.authors:
            text += f" by {self.author_line}"
        imprint = ", ".join(str(p) for p in (self.publisher, self.year) if p)
        if imprint:
            text += f" ({imprint})"
        extras = [e for e in (self.binding_label, "First edition" if self.first_edition else "", "Signed" if self.signed else "") if e]
        if extras:
            text += " " + ", ".join(extras)
        return cut(text, limit)

    def description_text(self) -> str:
        parts = ["\n".join(self.points)]
        if self.book_description:
            parts.append(self.book_description.strip())
        facts = [f for f in (f"ISBN {self.isbn13}" if self.isbn13 else "", f"{self.pages} pages" if self.pages else "",
                             f"SKU {self.sku}") if f]
        parts.append(" · ".join(facts))
        return "\n\n".join(p for p in parts if p)

    def description_html(self) -> str:
        """The description as HTML, every value escaped: it is shown on a storefront."""
        points = "".join(f"<li>{html.escape(p)}</li>" for p in self.points)
        body = f"<ul>{points}</ul>"
        if self.book_description:
            body += "".join(f"<p>{html.escape(p.strip())}</p>" for p in self.book_description.split("\n\n") if p.strip())
        facts = " · ".join(f for f in (f"ISBN {self.isbn13}" if self.isbn13 else "", f"{self.pages} pages" if self.pages else "",
                                       f"SKU {self.sku}") if f)
        return body + f"<p>{html.escape(facts)}</p>"

    def fingerprint(self) -> str:
        """A hash of everything listed: a channel is called again only when it changes."""
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, default=str).encode()).hexdigest()[:32]


def cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    head = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,:;(")
    return head + "…"


def unlistable(copy: Copy | None) -> str | None:
    """Why this copy may not be listed, or None when it may."""
    if copy is None:
        return "gone"
    if copy.status != Status.IN_STOCK:
        return copy.status
    if copy.hold_order_id:
        return "held for an order"
    if not copy.price_cents or copy.price_cents <= 0:
        return "no price"
    book = copy.book
    if not (book.title or "").strip():
        return "not catalogued"
    if not book.isbn13 and not book.book_authors.exists():
        return "not catalogued (no author or ISBN)"
    return None


def item_for(copy: Copy, *, price_cents: int | None = None) -> Item:
    """The buyer-facing item for a copy (call ``unlistable`` first: this assumes a price, or is given the
    one it was listed at, for a row that ends a listing)."""
    book = copy.book
    authors = tuple(ba.author.name for ba in book.book_authors.select_related("author").order_by("position"))
    subjects = tuple(sorted((bs.subject.name for bs in book.book_subjects.select_related("subject")), key=str.lower))
    return Item(
        sku=copy.sku, title=book.title, subtitle=book.subtitle, authors=authors, publisher=book.publisher, year=book.published_year,
        isbn13=book.isbn13, isbn10=book.isbn10, binding=book.binding, language=book.language, pages=book.pages,
        book_description=book.description, cover_url=book.cover_url, subjects=subjects, condition=copy.condition,
        jacket_condition=copy.jacket_condition, condition_notes=copy.condition_notes, first_edition=copy.first_edition,
        signed=copy.signed, weight_grams=copy.weight_grams, price_cents=price_cents or copy.price_cents or 0, currency=current().currency,
    )

