"""Orders, the one way stock leaves the shop.

Whatever the channel, a sale is an ``Order`` with a line per copy. The copy's row is locked while its
line is written, and the database allows a copy on one active line only, so two channels selling the
same book at once end with one sale and one clear error.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from ..core.audit import current_actor, iso, log_event
from ..core.errors import DomainError
from ..inventory.models import Copy, Status
from ..inventory.services import lock_copy, set_status
from .models import Channel, Fulfilment, Order, OrderLine, OrderStatus, Payment, PaymentMethod, PaymentStatus, Refund

PREFIX = {Channel.STORE: "S", Channel.WEB: "W", Channel.SHOPIFY: "SH", Channel.EBAY: "E", Channel.ABEBOOKS: "A",
          Channel.BIBLIO: "B", Channel.OTHER: "O"}
CHANNEL_PAYMENT = {Channel.SHOPIFY: PaymentMethod.SHOPIFY, Channel.EBAY: PaymentMethod.EBAY, Channel.ABEBOOKS: PaymentMethod.ABEBOOKS,
                   Channel.BIBLIO: PaymentMethod.BIBLIO, Channel.WEB: PaymentMethod.STRIPE}


class SalesError(DomainError):
    """An order rule was broken (an empty order, a copy already sold, a refund beyond what was paid)."""


def _actor():
    who = current_actor.get()
    return who if getattr(who, "is_authenticated", False) else None


def new_order(channel: str, **fields: Any) -> Order:
    """An order with its number (``S-000123``: the channel's letter and the id). Call inside ``atomic``."""
    if channel not in Channel.values:
        raise SalesError(f"channel must be one of: {', '.join(Channel.values)}")
    order = Order.objects.create(channel=channel, number=f"tmp-{timezone.now().timestamp()}", created_by=_actor(), **fields)
    order.number = f"{PREFIX[channel]}-{order.id:06d}"
    order.save(update_fields=["number"])
    return order


def add_line(order: Order, copy: Copy, price_cents: int) -> OrderLine:
    """Put a locked copy on an order. Raises ``SalesError`` when the copy is already on another active line."""
    if price_cents is None or price_cents < 0:
        raise SalesError(f"copy {copy.sku} needs a price that is not negative")
    try:
        with transaction.atomic():
            return OrderLine.objects.create(order=order, copy=copy, book_id=copy.book_id, sku=copy.sku, title=copy.book.title,
                                            price_cents=price_cents, cost_cents=copy.cost_cents)
    except IntegrityError as exc:
        raise SalesError(f"copy {copy.sku} is already on another order") from exc


def recompute(order: Order) -> Order:
    """The order's subtotal and total from its active lines (tax and shipping as set), and its payment status."""
    lines = order.lines.filter(active=True)
    order.subtotal_cents = lines.aggregate(s=Sum("price_cents"))["s"] or 0
    order.total_cents = max(0, order.subtotal_cents - order.discount_cents + order.shipping_cents + order.tax_cents)
    order.updated_at = timezone.now()
    order.save(update_fields=["subtotal_cents", "total_cents", "updated_at"])
    return order


def paid_cents(order: Order) -> int:
    received = order.payments.aggregate(s=Sum("amount_cents"))["s"] or 0
    refunded = order.refunds.aggregate(s=Sum("amount_cents"))["s"] or 0
    return received - refunded


def settle_payment_status(order: Order) -> Order:
    received = order.payments.aggregate(s=Sum("amount_cents"))["s"] or 0
    refunded = order.refunds.aggregate(s=Sum("amount_cents"))["s"] or 0
    if refunded and refunded >= received:
        status = PaymentStatus.REFUNDED
    elif refunded:
        status = PaymentStatus.PARTIALLY_REFUNDED
    elif received >= order.total_cents and (received or order.total_cents == 0):
        status = PaymentStatus.PAID
    else:
        status = PaymentStatus.UNPAID
    if status != order.payment_status:
        order.payment_status = status
        if status == PaymentStatus.PAID and order.paid_at is None:
            order.paid_at = timezone.now()
        order.save(update_fields=["payment_status", "paid_at"])
    return order


def quick_sale(ref: int | str, *, price_cents: int | None = None, channel: str = Channel.STORE, sold_at: datetime | None = None,
               payment_method: str | None = None, reference: str | None = None) -> Order:
    """Sell one copy at once: an order of one line, placed, paid and handed over. This is ``bookstore sell``
    and ``POST /copies/{sku}/sell``; the till builds an order line by line instead."""
    at = sold_at or timezone.now()
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "sell it")
        if copy.hold_order_id:
            raise SalesError(f"copy {copy.sku} is held for order {copy.hold_order_id}")
        price = copy.price_cents if price_cents is None else price_cents
        if price is None:
            raise SalesError(f"copy {copy.sku} has no price; give one")
        if price < 0:
            raise SalesError("price cannot be negative")
        order = new_order(channel, status=OrderStatus.FULFILLED, fulfilment=Fulfilment.CARRY_OUT, placed_at=at, fulfilled_at=at,
                          currency="USD")
        line = add_line(order, copy, price)
        recompute(order)
        if price > 0:
            Payment.objects.create(order=order, method=payment_method or CHANNEL_PAYMENT.get(channel, PaymentMethod.OTHER),
                                   amount_cents=price, reference=reference, received_at=at, recorded_by=_actor())
        settle_payment_status(order)
        set_status(copy, Status.SOLD, sold_at=at)
        log_event("copy.sold", book_id=copy.book_id, copy_id=copy.id, order_id=order.id, sku=copy.sku, price_cents=price,
                  channel=channel, sale_id=line.id)
    return order


def return_copy(ref: int | str, *, refund: bool = True, method: str | None = None, reason: str = "") -> OrderLine:
    """A sold copy comes back: its line is returned, the copy is in stock where it was, and (by default) its
    price is refunded the way it was paid."""
    with transaction.atomic():
        copy = lock_copy(ref, (Status.SOLD,), "take it back")
        line = (OrderLine.objects.select_for_update().select_related("order")
                .filter(copy=copy, active=True, returned_at__isnull=True).order_by("-id").first())
        now = timezone.now()
        if line is not None:
            line.active, line.returned_at = False, now
            order = line.order
            if refund and line.price_cents > 0 and paid_cents(order) > 0:
                amount = min(line.price_cents, paid_cents(order))
                first = order.payments.order_by("id").first()
                Refund.objects.create(order=order, amount_cents=amount, method=method or (first.method if first else PaymentMethod.OTHER),
                                      reason=reason or "returned", line_ids=[line.id], created_by=_actor())
                line.refund_cents = amount
            line.save(update_fields=["active", "returned_at", "refund_cents"])
            settle_payment_status(order)
        set_status(copy, Status.IN_STOCK, sold_at=None)
        log_event("copy.returned", book_id=copy.book_id, copy_id=copy.id, order_id=line.order_id if line else None, sku=copy.sku,
                  sale_id=line.id if line else None)
    return line


def order_dict(order: Order, *, lines: bool = True) -> dict[str, Any]:
    data = {
        "id": order.id, "number": order.number, "channel": order.channel, "external_id": order.external_id, "status": order.status,
        "payment_status": order.payment_status, "fulfilment": order.fulfilment, "customer_id": order.customer_id,
        "email": order.email, "name": order.name, "currency": order.currency, "subtotal_cents": order.subtotal_cents,
        "discount_cents": order.discount_cents, "shipping_cents": order.shipping_cents, "tax_cents": order.tax_cents,
        "total_cents": order.total_cents, "paid_cents": paid_cents(order), "needs_attention": order.needs_attention,
        "attention_reason": order.attention_reason, "note": order.note, "shipping_address": order.shipping_address,
        "created_at": iso(order.created_at), "placed_at": iso(order.placed_at), "paid_at": iso(order.paid_at),
        "fulfilled_at": iso(order.fulfilled_at), "cancelled_at": iso(order.cancelled_at), "hold_expires_at": iso(order.hold_expires_at),
        "created_by": getattr(order.created_by, "email", None),
    }
    if lines:
        data["lines"] = [{"id": line.id, "copy_id": line.copy_id, "book_id": line.book_id, "sku": line.sku, "title": line.title,
                          "price_cents": line.price_cents, "cost_cents": line.cost_cents, "tax_cents": line.tax_cents,
                          "active": line.active, "returned_at": iso(line.returned_at), "refund_cents": line.refund_cents}
                         for line in order.lines.order_by("id")]
        data["payments"] = [{"id": p.id, "method": p.method, "amount_cents": p.amount_cents, "tendered_cents": p.tendered_cents,
                             "change_cents": p.change_cents, "reference": p.reference, "received_at": iso(p.received_at)}
                            for p in order.payments.order_by("id")]
        data["refunds"] = [{"id": r.id, "method": r.method, "amount_cents": r.amount_cents, "reference": r.reference,
                            "reason": r.reason, "created_at": iso(r.created_at)} for r in order.refunds.order_by("id")]
    return data
