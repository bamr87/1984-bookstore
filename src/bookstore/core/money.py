"""Money is stored as integer cents. These convert to and from what people type and read."""

from __future__ import annotations

import re

_AMOUNT = re.compile(r"^\s*[$£€]?\s*(\d{1,6})(?:[.,](\d{1,2}))?\s*$")


def parse(value: str | int | float | None) -> int | None:
    """``"3.50"``, ``"$3.50"``, ``"3,50"``, ``"12"`` -> cents. ``None`` or blank -> ``None``."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("not an amount")
    if isinstance(value, int):
        return value * 100
    if isinstance(value, float):
        return round(value * 100)
    if not str(value).strip():
        return None
    match = _AMOUNT.match(str(value))
    if not match:
        raise ValueError(f"not an amount: {value!r}")
    whole, frac = match.group(1), (match.group(2) or "0").ljust(2, "0")
    return int(whole) * 100 + int(frac)


def looks_like_amount(value: str) -> bool:
    return bool(re.fullmatch(r"\s*[$£€]?\s*\d{1,5}[.,]\d{2}\s*", value))


def fmt(cents: int | None, currency: str = "USD") -> str:
    if cents is None:
        return "—"
    symbol = {"USD": "$", "GBP": "£", "EUR": "€"}.get(currency.upper(), "")
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{symbol}{cents // 100:,}.{cents % 100:02d}" + ("" if symbol else f" {currency.upper()}")
