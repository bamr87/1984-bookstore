"""The cart: the SKUs of the copies a visitor picked, kept in their session.

Nothing is held while a book sits in a cart: a copy is unique, and someone else may buy it first, at the
till or on another channel. The cart says so plainly when it notices, and drops the copy. Copies are held
only from checkout (``checkout.begin``), for the life of the payment page; while that order is pending its
copies still count as this cart's.
"""

from __future__ import annotations

import re
from typing import Any

from django.http import HttpRequest

from ..conf import current
from ..inventory.models import Copy, Status
from ..sales.models import Order, OrderStatus

CART = "cart"                  # session keys
SHIP_TO = "ship_to"
PENDING = "checkout_order"     # the open web order of this session's latest checkout
MAX_ITEMS = 50                 # Stripe Checkout takes up to 100 lines; a shop's basket is never near that
SKU = re.compile(r"^[A-Za-z0-9._-]{1,40}$")


def skus(request: HttpRequest) -> list[str]:
    value = request.session.get(CART)
    return [s for s in value if isinstance(s, str) and SKU.match(s)] if isinstance(value, list) else []


def _save(request: HttpRequest, items: list[str]) -> None:
    request.session[CART] = list(dict.fromkeys(items))[:MAX_ITEMS]


def count(request: HttpRequest) -> int:
    return len(skus(request))


def pending_order_id(request: HttpRequest) -> int | None:
    value = request.session.get(PENDING)
    if not isinstance(value, int):
        return None
    return Order.objects.filter(id=value, channel="web", status=OrderStatus.OPEN).values_list("id", flat=True).first()


def _available(copy: Copy, pending: int | None) -> bool:
    if copy.price_cents is None:
        return False
    return copy.status == Status.IN_STOCK or (copy.status == Status.RESERVED and pending is not None and copy.hold_order_id == pending)


def add(request: HttpRequest, sku: str) -> str:
    """Put a copy in the cart. Returns a plain message for the page."""
    sku = (sku or "").strip()
    copy = Copy.objects.select_related("book").filter(sku=sku).first() if SKU.match(sku) else None
    if copy is None:
        return "That copy is not in the catalog."
    have = skus(request)
    if sku in have:
        return f"{copy.book.title} is already in your cart."
    if not _available(copy, pending_order_id(request)):
        return f"That copy of {copy.book.title} is no longer available."
    if len(have) >= MAX_ITEMS:
        return f"A cart holds at most {MAX_ITEMS} books."
    _save(request, [*have, sku])
    return f"{copy.book.title} is in your cart."


def remove(request: HttpRequest, sku: str) -> None:
    _save(request, [s for s in skus(request) if s != (sku or "").strip()])


def drop(request: HttpRequest, gone: list[str]) -> None:
    _save(request, [s for s in skus(request) if s not in gone])


def ship_to(request: HttpRequest) -> str:
    countries = current().ship_countries
    chosen = request.session.get(SHIP_TO)
    return chosen if chosen in countries else countries[0]


def set_ship_to(request: HttpRequest, country: str) -> bool:
    country = (country or "").strip().upper()
    if country not in current().ship_countries:
        return False
    request.session[SHIP_TO] = country
    return True


def contents(request: HttpRequest) -> dict[str, Any]:
    """The cart's copies with their book and price, in the order they were added. A copy that has sold or
    gone since is taken out, and its title returned in ``gone`` for the page to say so."""
    wanted = skus(request)
    pending = pending_order_id(request)
    copies = {c.sku: c for c in Copy.objects.select_related("book").filter(sku__in=wanted)}
    lines, gone = [], []
    for sku in wanted:
        copy = copies.get(sku)
        if copy is None or not _available(copy, pending):
            gone.append((sku, copy.book.title if copy else sku))
            continue
        lines.append({"sku": sku, "book_id": copy.book_id, "title": copy.book.title, "condition": copy.get_condition_display(),
                      "first_edition": copy.first_edition, "signed": copy.signed, "price_cents": copy.price_cents})
    if gone:
        drop(request, [sku for sku, _ in gone])
    return {"lines": lines, "gone": [title for _, title in gone], "subtotal_cents": sum(line["price_cents"] for line in lines),
            "country": ship_to(request), "pending": pending}
