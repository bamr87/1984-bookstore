"""Template filters for the store's pages: a price as buyers read it."""

from __future__ import annotations

from django import template

from ...conf import current
from ...core.templatetags.shop import cents

register = template.Library()
SIGNS = {"USD": "$", "CAD": "CA$", "AUD": "A$", "GBP": "£", "EUR": "€"}


@register.filter
def price(value) -> str:
    """1250 -> "$12.50" in the shop's currency; None -> ""."""
    if value is None or value == "":
        return ""
    currency = current().currency
    sign = SIGNS.get(currency)
    return f"{sign}{cents(value)}" if sign else f"{cents(value)} {currency}"
