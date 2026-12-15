"""Inventory cards: the handwritten or typed index cards a used bookstore keeps per title.

The 2023 scans were photos of these, read by Google Document AI. A card's text arrives as lines such
as ``3.50 / Austen, Jane / Mansfield Park / paper / Brit / Penguin / 41% / 3-84 / 2``. This module
sorts the lines it can recognise (a price, a quantity, a date, a binding, a "Last, First" name) and
keeps the rest, unclassified, for a person to read. It guesses no titles and drops no words.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..core.money import looks_like_amount, parse
from ..core.text import fold, name_likeness

BINDINGS = {
    "paper": "paperback", "paperback": "paperback", "pb": "paperback", "p b": "paperback", "pbk": "paperback",
    "trade": "trade_paperback", "trade paper": "trade_paperback", "tpb": "trade_paperback",
    "mm": "mass_market", "mass market": "mass_market", "mmpb": "mass_market",
    "cloth": "hardcover", "hc": "hardcover", "hb": "hardcover", "hardcover": "hardcover", "hardback": "hardcover",
    "hard": "hardcover", "boards": "hardcover", "lib": "library_binding", "library": "library_binding",
}


@dataclass
class Card:
    lines: list[str]
    price_cents: int | None = None
    other_amounts: list[int] = field(default_factory=list)
    quantity: int | None = None
    date: str | None = None
    percent: str | None = None
    binding: str | None = None
    names: list[str] = field(default_factory=list)
    text: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)


def parse_card(text: str | None) -> Card:
    lines = [" ".join(line.split()) for line in (text or "").splitlines() if line.strip()]
    card = Card(lines=lines)
    for line in lines:
        folded = fold(line)
        if looks_like_amount(line):
            cents = parse(line)
            if card.price_cents is None:
                card.price_cents = cents
            elif cents is not None:
                card.other_amounts.append(cents)
        elif re.fullmatch(r"\d{1,3}\s*%", line):
            card.percent = card.percent or line.replace(" ", "")
        elif re.fullmatch(r"\d{1,2}[-/]\d{2}(?:\d{2})?", line):
            card.date = card.date or line
        elif re.fullmatch(r"\d{1,3}", line):
            if card.quantity is None and 0 < int(line) < 1000:
                card.quantity = int(line)
            else:
                card.ignored.append(line)
        elif folded in BINDINGS:
            card.binding = card.binding or BINDINGS[folded]
        elif not re.search(r"[A-Za-z]{2}", line):
            card.ignored.append(line)
        elif name_likeness(line) >= 0.9:
            card.names.append(line)
        else:
            card.text.append(line)
    return card


def repair_title(title: str | None, lines: list[str]) -> str | None:
    """A cut-off title restored from the card line that contains it: ``field Park`` -> ``Mansfield Park``.

    Only an exact (folded) suffix or infix of one line counts, and only when it is at least two
    words or six letters, so a stray word never pulls in an unrelated line.
    """
    if not title:
        return title
    needle = fold(title)
    if len(needle) < 6 and " " not in needle:
        return title
    best = None
    for line in lines:
        hay = fold(line)
        if hay != needle and needle in hay and len(hay) <= len(needle) + 25:
            if best is None or len(fold(best)) > len(hay):
                best = line
    return best or title
