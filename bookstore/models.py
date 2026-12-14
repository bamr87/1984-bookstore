"""The two shapes that move between scanning, matching and the catalog.

An ``Observation`` is what one scan saw (a barcode, an inventory card, a CSV row), verbatim enough to
be checked later. A ``Candidate`` is a book a metadata provider offers as the match for it.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

CONDITIONS = ("new", "fine", "very_good", "good", "fair", "poor")
BINDINGS = ("paperback", "hardcover", "mass_market", "trade_paperback", "library_binding", "board", "spiral", "other")

# The 1978-84 inventory cards. A carded book was in print when the shop received it: published no later
# than its first receipt, and no later than 1984 when its card has no receipt in those years (a receipt
# outside them is a later reorder or a misread date, so it says nothing about the printing).
CARD_SOURCES = frozenset({"card", "docai", "legacy"})
CARD_YEARS = (1978, 1984)


def card_published_by(receipt_years: Iterable[int | None]) -> int:
    """The latest year a carded book can have been published."""
    valid = [y for y in receipt_years if y and CARD_YEARS[0] <= y <= CARD_YEARS[1]]
    return min(valid) if valid else CARD_YEARS[1]


@dataclass
class Observation:
    source: str
    source_ref: str | None = None
    isbn: str | None = None          # a scanned or typed ISBN: trusted once it passes its checksum
    isbn_hint: str | None = None     # an ISBN from an untrusted source (a legacy guess): verified before use
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    publisher: str | None = None
    binding: str | None = None
    section: str | None = None
    year: int | None = None
    price_cents: int | None = None
    cost_cents: int | None = None
    quantity: int | None = None      # how many copies the source says exist
    receive: int = 0                 # how many copies to put into stock when the scan is accepted
    condition: str | None = None
    location: str | None = None
    published_by: int | None = None  # the copy was published no later than this year (a 1978-84 card); None: a book in hand today
    notes: list[str] = field(default_factory=list)
    raw: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("raw", None)
        return {k: v for k, v in data.items() if v not in (None, [], "")}

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, raw: dict[str, Any] | None = None) -> "Observation":
        known = {f for f in cls.__dataclass_fields__}  # noqa: C416
        obs = cls(**{k: v for k, v in data.items() if k in known and k != "raw"})
        obs.raw = raw
        return obs


@dataclass
class Candidate:
    provider: str
    title: str
    authors: list[str] = field(default_factory=list)
    subtitle: str | None = None
    isbn13: str | None = None
    isbn10: str | None = None
    publisher: str | None = None
    year: int | None = None
    pages: int | None = None
    language: str | None = None
    subjects: list[str] = field(default_factory=list)
    description: str | None = None
    cover_url: str | None = None
    work_key: str | None = None
    edition_count: int | None = None
    score: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Candidate":
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})
