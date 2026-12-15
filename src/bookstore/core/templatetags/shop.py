"""Template filters for the shop's pages: money from integer cents."""

from __future__ import annotations

from django import template

register = template.Library()


@register.filter
def cents(value) -> str:
    """1250 -> "12.50"; -200 -> "-2.00"; None -> "" (money is integer cents everywhere inside)."""
    if value is None or value == "":
        return ""
    amount = int(value)
    sign = "-" if amount < 0 else ""
    amount = abs(amount)
    return f"{sign}{amount // 100:,}.{amount % 100:02d}"
