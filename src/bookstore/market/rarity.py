"""Signs that a book is rare: which of the shop's books are worth a closer look before they are priced.

Nothing here is an appraisal. Rarity is read from what the catalog already knows about each book,
each sign with the points it adds and a sentence that says why:

- **the market**: no copy of any of its ISBNs on offer, or only one; a seller asking a high price where
  nobody offers a copy, for its own edition (or, without one, an edition ranked against its card; never
  another printing of the work: ``market.services`` sets such prices aside from the value);
- **the value**: used copies that sell high;
- **the printing**: few editions of the work in Open Library (``books.edition_count``, from the
  mirror: rarely reprinted), and an old printing;
- **the card**: a high list price in 1978-84 dollars (art books, fine and limited editions).

A score of ``RARE`` or more reads "rare", of ``SCARCE`` or more "scarce". Kept in ``book_rarity`` and
worked out again each time the books are valued.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..catalog.models import Book, BookEdition
from ..catalog.services import authors_of
from ..core import money
from . import services as market
from .models import BookRarity, BookValue

RARE, SCARCE = 60, 35
LEVELS = ("rare", "scarce")


def _signals(facts: dict[str, Any], currency: str) -> list[dict[str, Any]]:
    def sign(code: str, points: int, text: str) -> dict[str, Any]:
        return {"code": code, "points": points, "text": text}

    def fmt(cents: int) -> str:
        return money.fmt(cents, currency)

    out = []
    asked, known, copies, asking = facts["asked"], facts["known"], facts["copies"], facts["asking"]
    if known and not copies:
        out.append(sign("no_copy", 25, f"no copy on offer: the market knows {known} of its ISBNs and has none of them"))
    elif asked and not known:
        out.append(sign("unknown", 10, f"no seller lists any of its {asked} ISBNs"))
    elif copies == 1:
        out.append(sign("one_copy", 10, "only one copy on offer"))
    if asking and asking >= 7500:
        out.append(sign("asking", 25, f"a seller asks {fmt(asking)} where nobody offers a copy"))
    elif asking and asking >= 2500:
        out.append(sign("asking", 15, f"a seller asks {fmt(asking)} where nobody offers a copy"))
    value, sure = facts["value"], facts["confidence"] in ("high", "medium")
    if value and value >= 5000:
        out.append(sign("value", 30 if sure else 15, f"used copies sell for about {fmt(value)}"))
    elif value and value >= 2500:
        out.append(sign("value", 15 if sure else 8, f"used copies sell for about {fmt(value)}"))
    editions = facts["editions"]
    if editions:
        if editions == 1:
            out.append(sign("one_edition", 15, "Open Library knows a single edition of the work: never reprinted"))
        elif editions <= 3:
            out.append(sign("few_editions", 10, f"Open Library knows only {editions} editions of the work"))
        elif editions <= 6:
            out.append(sign("few_editions", 5, f"Open Library knows only {editions} editions of the work"))
    printed = facts["printed"]
    if printed and printed <= 1950:
        out.append(sign("old", 10, f"its edition was printed in {printed}"))
    elif printed and printed <= 1965:
        out.append(sign("old", 5, f"its edition was printed in {printed}"))
    listed = facts["listed"]
    if listed and listed >= 2500:
        out.append(sign("dear", 10, f"listed at {fmt(listed)} on its card: an expensive book in 1978-84"))
    elif listed and listed >= 1500:
        out.append(sign("dear", 5, f"listed at {fmt(listed)} on its card"))
    return out


def _facts(row: dict[str, Any], relation: dict[str, str], quotes: list[dict[str, Any]]) -> dict[str, Any]:
    found = [q for q in quotes if q["found"]]
    copies = sum((q["used_offers"] or 0) + (q["new_offers"] or 0) for q in found)
    # An asking price counts only where it may be this copy's: on its own edition when it has one (a 1975
    # Ballantine Fellowship of the Ring carries $793.13, while the shop's probable 1977 printing sells for $7);
    # otherwise on the editions ranked against its card, any of which may be it. Never on other printings of the work.
    own = {"confirmed", "probable"} if {"confirmed", "probable"} & set(relation.values()) else {"edition"}
    asking = max((q["market_cents"] for q in found if q["market_cents"] and not (q["used_offers"] or q["new_offers"])
                  and relation.get(q["isbn13"]) in own), default=None)
    priced = row["basis"] not in (None, "similar")
    return {"asked": len({q["isbn13"] or q["id"] for q in quotes}), "known": len({q["isbn13"] or q["id"] for q in found}),
            "copies": copies, "asking": asking, "value": row["value_cents"] if priced else None,
            "confidence": row["confidence"] if priced else None, "editions": row["edition_count"],
            "printed": row["printed"], "listed": row["listed"]}


def assess(*, currency: str = "USD") -> dict[str, int]:
    """Score every book again; returns how many read rare and scarce."""
    values = {v["book_id"]: v for v in BookValue.objects.values("book_id", "value_cents", "basis", "confidence")}
    printed = dict(BookEdition.objects.filter(Q(confirmed=True) | Q(probable=True)).order_by("book_id", "-confirmed", "rank")
                   .distinct("book_id").values_list("book_id", "published_year"))
    cards = market.first_cards()
    relations = market._relations()
    by_isbn, by_book = market._grouped(market._latest(None, None))
    stamp = timezone.now()
    tally = {"rare": 0, "scarce": 0}
    rows: list[BookRarity] = []
    for book_id, edition_count in Book.objects.order_by("id").values_list("id", "edition_count"):
        value = values.get(book_id, {})
        row = {"edition_count": edition_count, "value_cents": value.get("value_cents"), "basis": value.get("basis"),
               "confidence": value.get("confidence"), "printed": printed.get(book_id),
               "listed": market.whole_cents(cards.get(book_id, {}).get("list_price_cents"))}
        relation = relations.get(book_id, {})
        quotes = [q for isbn13 in relation for q in by_isbn.get(isbn13, [])] + by_book.get(book_id, [])
        facts = _facts(row, relation, quotes)
        signals = _signals(facts, currency)
        if not signals:
            continue
        score = min(100, sum(s["points"] for s in signals))
        level = "rare" if score >= RARE else "scarce" if score >= SCARCE else None
        if level:
            tally[level] += 1
        rows.append(BookRarity(book_id=book_id, score=score, level=level, signals=signals, asking_cents=facts["asking"], computed_at=stamp))
    with transaction.atomic():
        market.serialized("book_rarity")
        BookRarity.objects.all().delete()
        BookRarity.objects.bulk_create(rows, batch_size=1000)
    return tally


def rarity_of(book_id: int) -> dict[str, Any] | None:
    """A book's signs of rarity (``book_rarity`` as a dict), or None."""
    return BookRarity.objects.filter(book_id=book_id).values("score", "level", "signals", "asking_cents", "computed_at").first()


def rarest(*, limit: int = 20, level: str | None = None) -> list[dict[str, Any]]:
    """The books that read rare or scarce, highest score first."""
    levels = (level,) if level else LEVELS
    rows = list(BookRarity.objects.filter(level__in=levels).select_related("book").order_by("-score", "book__sort_title")[:limit])
    values = {v["book_id"]: v for v in BookValue.objects.filter(book_id__in=[r.book_id for r in rows]).values("book_id", "value_cents", "basis")}
    return [{"book_id": r.book_id, "title": r.book.title, "published_year": r.book.published_year, "score": r.score, "level": r.level,
             "signals": r.signals, "asking_cents": r.asking_cents, "value_cents": values.get(r.book_id, {}).get("value_cents"),
             "basis": values.get(r.book_id, {}).get("basis"), "authors": authors_of(r.book_id)} for r in rows]
