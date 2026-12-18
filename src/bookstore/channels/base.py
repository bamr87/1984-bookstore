"""What every channel adapter does, and the channel order every provider's order is read into.

An adapter lists a copy (``upsert``), ends a listing (``end``), says which SKUs are live on the channel
(``remote_live``, for the reconcile run, where the channel can say), and pushes a shipment's tracking back
(``push_fulfilment``). Biblio has no listing API: its adapter is ``batch``, and its listings change when the
next file is uploaded.

A provider's order is read into a ``ChannelOrder`` (amounts in integer cents, parsed exactly from the
provider's decimal text), and ``services.import_order`` makes it a ``sales.Order`` the same way for all.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:
    from ..sales.models import Order, Shipment
    from .content import Item
    from .models import Listing


@dataclass
class Result:
    """What a channel said after a listing call."""

    external_id: str | None = None
    external_url: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChannelLine:
    sku: str | None
    price_cents: int
    quantity: int = 1
    external_line_id: str | None = None
    title: str = ""


@dataclass
class ChannelOrder:
    channel: str
    external_id: str
    lines: list[ChannelLine]
    currency: str = "USD"
    shipping_cents: int = 0
    tax_cents: int = 0
    discount_cents: int = 0
    paid_cents: int | None = None          # what the channel took from the buyer for the shop; None: not paid yet
    payment_reference: str | None = None   # unique per channel: a webhook or poll delivered twice records one payment
    paid_at: datetime | None = None
    placed_at: datetime | None = None
    email: str | None = None
    name: str = ""
    phone: str = ""
    shipping_address: dict[str, Any] | None = None
    note: str = ""
    data: dict[str, Any] = field(default_factory=dict)   # kept on the order: the ids a fulfilment needs later


class Adapter:
    name = ""
    label = ""
    batch = False   # listings change by uploading a file, not one call per copy

    def upsert(self, item: "Item", listing: "Listing") -> Result:
        raise NotImplementedError

    def end(self, listing: "Listing") -> Result:
        raise NotImplementedError

    def remote_live(self) -> Iterable[tuple[str, str | None]]:
        """(SKU, external id) for every listing live on the channel, where the channel can say."""
        return ()

    def push_fulfilment(self, order: "Order", shipment: "Shipment") -> dict[str, Any]:
        raise NotImplementedError


def cents(value: Any, *, provider: str = "", what: str = "amount") -> int:
    """A provider's amount (``"12.50"``, ``12.5`` or ``{"value": "12.50"}``) as integer cents, parsed exactly:
    a float from JSON is read through its text, never multiplied as a float."""
    from .http import ProviderError

    if isinstance(value, dict):
        value = value.get("value", value.get("amount"))
    if value is None or value == "":
        return 0
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ProviderError(provider, f"{what} is not an amount: {value!r}") from exc
    if not amount.is_finite():
        raise ProviderError(provider, f"{what} is not an amount: {value!r}")
    return int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
