"""What every page of the store needs in its frame: whether checkout is open and how full the cart is."""

from __future__ import annotations

from ..conf import current
from . import cart


def store(request) -> dict:
    session = getattr(request, "session", None)
    return {"CHECKOUT_OPEN": current().checkout_open, "CART_COUNT": cart.count(request) if session is not None else 0}
