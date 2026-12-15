"""ISBN arithmetic: validate, normalize and convert ISBN-10 / ISBN-13, and find ISBNs in text.

Every ISBN the platform stores is a valid ISBN-13 string of digits (no hyphens). An ISBN-10 is
kept alongside it only when the book has one (978-prefixed). Nothing here touches the network.
"""

from __future__ import annotations

import re

_SEPARATORS = re.compile(r"[\s\-‐‑‒–—.]")
_LABEL = re.compile(r"^ISBN(?:[\s\-]?1[03])?\s*:?\s*", re.IGNORECASE)
# A run that could be an ISBN in free text: 10 or 13 characters of digits (and a final X),
# optionally broken by hyphens or spaces, optionally labelled "ISBN", "ISBN-10:" and so on.
_CANDIDATE = re.compile(r"(?<![\dXx])(?:97[89][\s\-]?)?(?:\d[\s\-]?){9}[\dXx](?![\dXx])")


def compact(value: str | None) -> str:
    """Strip separators and upper-case a trailing x. ``"0-14-143980-7"`` -> ``"0141439807"``."""
    if not value:
        return ""
    value = _LABEL.sub("", str(value).strip())
    return _SEPARATORS.sub("", value).upper()


def isbn10_check_digit(first9: str) -> str:
    total = sum((10 - i) * int(d) for i, d in enumerate(first9))
    check = (11 - total % 11) % 11
    return "X" if check == 10 else str(check)


def isbn13_check_digit(first12: str) -> str:
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def is_isbn10(value: str | None) -> bool:
    v = compact(value)
    return bool(re.fullmatch(r"\d{9}[\dX]", v)) and isbn10_check_digit(v[:9]) == v[9]


def is_isbn13(value: str | None) -> bool:
    v = compact(value)
    return bool(re.fullmatch(r"97[89]\d{10}", v)) and isbn13_check_digit(v[:12]) == v[12]


def to_isbn13(value: str | None) -> str | None:
    """Return the ISBN-13 for a valid ISBN-10 or ISBN-13 (or Bookland EAN), else ``None``."""
    v = compact(value)
    if is_isbn13(v):
        return v
    if is_isbn10(v):
        body = "978" + v[:9]
        return body + isbn13_check_digit(body)
    return None


def to_isbn10(value: str | None) -> str | None:
    """Return the ISBN-10 for a 978-prefixed ISBN, else ``None`` (979 ISBNs have no ISBN-10)."""
    v = compact(value)
    if is_isbn10(v):
        return v
    if is_isbn13(v) and v.startswith("978"):
        body = v[3:12]
        return body + isbn10_check_digit(body)
    return None


def normalize(value: str | None) -> str | None:
    """The canonical form the catalog stores: a valid ISBN-13, or ``None``."""
    return to_isbn13(value)


def find_isbns(text: str | None) -> list[str]:
    """Every valid ISBN in ``text``, as ISBN-13, in order of appearance, without duplicates."""
    if not text:
        return []
    found: list[str] = []
    for match in _CANDIDATE.finditer(text):
        isbn = to_isbn13(match.group(0))
        if isbn and isbn not in found:
            found.append(isbn)
    return found


def from_barcode(code: str | None) -> str | None:
    """An ISBN-13 from a scanned barcode payload.

    A book's EAN-13 *is* its ISBN-13 (Bookland prefixes 978/979). Scanners that read the 5-digit
    price add-on deliver 18 digits; the first 13 are the ISBN. A keyboard-wedge scanner may also send
    an ISBN-10 typed by hand.
    """
    v = compact(code)
    if len(v) == 18 and v.isdigit():
        v = v[:13]
    return to_isbn13(v)
