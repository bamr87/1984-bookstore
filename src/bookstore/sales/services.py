"""Orders, the one way stock leaves the shop.

Whatever the channel (the till, the web store, Shopify, the marketplaces), a sale is an ``Order`` with a
line per copy, built from the same few steps:

    open_order -> add_copy ... -> record_payment ... -> place -> fulfil
                                                     \\-> cancel (before it is fulfilled)
    placed or fulfilled -> refund (lines back on the shelf, or withdrawn if damaged)

A copy on an open order is *held*: reserved for that order until it is placed or the hold expires. The
copy's row is locked while its line is written, and the database allows a copy on one active line only,
so two channels selling the same book at once end with one sale and one clear error.

Money is integer cents throughout. The till's sales tax is ``BOOKSTORE_POS_TAX_RATE`` on the subtotal
after discount, rounded half up, and spread over the lines so a refund of one line returns its share.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from ..conf import current
from ..core.audit import current_actor, iso, log_event
from ..core.errors import DomainError
from ..inventory.models import Copy, Status
from ..inventory.services import lock_copy, set_status
from .models import (
    Channel,
    Customer,
    Fulfilment,
    Order,
    OrderLine,
    OrderStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Refund,
    Shipment,
)

PREFIX = {Channel.STORE: "S", Channel.WEB: "W", Channel.SHOPIFY: "SH", Channel.EBAY: "E", Channel.ABEBOOKS: "A",
          Channel.BIBLIO: "B", Channel.OTHER: "O"}
CHANNEL_PAYMENT = {Channel.SHOPIFY: PaymentMethod.SHOPIFY, Channel.EBAY: PaymentMethod.EBAY, Channel.ABEBOOKS: PaymentMethod.ABEBOOKS,
                   Channel.BIBLIO: PaymentMethod.BIBLIO, Channel.WEB: PaymentMethod.STRIPE}
TILL_METHODS = (PaymentMethod.CASH, PaymentMethod.CARD, PaymentMethod.CHECK, PaymentMethod.STORE_CREDIT, PaymentMethod.OTHER)
# Payment providers that give money back themselves: method -> callable(order, amount_cents, reason) returning
# the provider's refund id. ``refund`` calls one before it records a refund nobody has made yet (no reference),
# so money taken online goes back the way it came; if the call fails, nothing is refunded or recorded.
REFUND_PROVIDERS: dict[str, Callable[[Order, int, str], str]] = {}
FULFILMENT_TRIGGERS: list = []   # callables(order_id) run after ``fulfil`` commits: the shipped email, the channels' updates


class SalesError(DomainError):
    """An order rule was broken (an empty order, a copy already sold, a refund beyond what was paid)."""


def _actor():
    who = current_actor.get()
    return who if getattr(who, "is_authenticated", False) else None


def _locked(order_id: int) -> Order:
    order = Order.objects.select_for_update().filter(id=order_id).first()
    if order is None:
        raise SalesError(f"no order {order_id}")
    return order


def get_order(order_id: int | str) -> Order:
    text = str(order_id).strip()
    order = Order.objects.filter(id=int(text)).first() if text.isdigit() else Order.objects.filter(number__iexact=text).first()
    if order is None:
        raise SalesError(f"no order {order_id}")
    return order


# -- making an order -------------------------------------------------------------------------------
def new_order(channel: str, **fields: Any) -> Order:
    """An order with its number (``S-000123``: the channel's letter and the id). Call inside ``atomic``."""
    if channel not in Channel.values:
        raise SalesError(f"channel must be one of: {', '.join(Channel.values)}")
    fields.setdefault("currency", current().currency)
    order = Order.objects.create(channel=channel, number=f"tmp-{timezone.now().timestamp()}", created_by=_actor(), **fields)
    order.number = f"{PREFIX[channel]}-{order.id:06d}"
    order.save(update_fields=["number"])
    return order


def find_customer(email: str | None, *, name: str = "", phone: str = "") -> Customer | None:
    """The customer with this email (made if new), or None without an email."""
    if not email:
        return None
    email = email.strip().lower()
    customer = Customer.objects.filter(email__iexact=email).first()
    if customer is None:
        try:
            with transaction.atomic():
                customer = Customer.objects.create(email=email, name=name, phone=phone)
        except IntegrityError:
            customer = Customer.objects.get(email__iexact=email)
    return customer


def open_order(channel: str = Channel.STORE, *, fulfilment: str | None = None, email: str | None = None, name: str = "",
               phone: str = "", note: str = "", hold_minutes: int | None = None, external_id: str | None = None,
               channel_data: dict | None = None, shipping_address: dict | None = None) -> Order:
    """Start an order. Its copies are held until it is placed, or until the hold runs out."""
    if fulfilment is None:
        fulfilment = Fulfilment.CARRY_OUT if channel == Channel.STORE else Fulfilment.SHIP
    if fulfilment not in Fulfilment.values:
        raise SalesError(f"fulfilment must be one of: {', '.join(Fulfilment.values)}")
    settings = current()
    minutes = hold_minutes if hold_minutes is not None else (settings.till_hold_minutes if channel == Channel.STORE else settings.checkout_hold_minutes)
    with transaction.atomic():
        order = new_order(channel, fulfilment=fulfilment, email=email or None, name=name, phone=phone, note=note,
                          customer=find_customer(email, name=name, phone=phone), external_id=external_id or None,
                          channel_data=channel_data, shipping_address=shipping_address,
                          hold_expires_at=timezone.now() + timedelta(minutes=minutes))
        log_event("order.opened", order_id=order.id, number=order.number, channel=channel)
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


def add_copy(order_id: int, ref: int | str, *, price_cents: int | None = None) -> Order:
    """Hold a copy for an open order at its ticket price (or ``price_cents``). A copy reserved for someone by
    hand (``bookstore reserve``) can be sold; one held by another order cannot."""
    with transaction.atomic():
        order = _locked(order_id)
        if order.status != OrderStatus.OPEN:
            raise SalesError(f"order {order.number} is {order.status}; copies go on open orders")
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "sell it")
        if copy.hold_order_id == order.id:
            raise SalesError(f"copy {copy.sku} is already on this order")
        if copy.hold_order_id:
            raise SalesError(f"copy {copy.sku} is held for order {copy.hold_order.number}")
        price = copy.price_cents if price_cents is None else price_cents
        if price is None:
            raise SalesError(f"copy {copy.sku} has no price; give one")
        line = add_line(order, copy, price)
        set_status(copy, Status.RESERVED, hold_order=order, held_until=order.hold_expires_at)
        _reprice(order)
        log_event("order.line_added", copy_id=copy.id, order_id=order.id, sku=copy.sku, price_cents=price, line_id=line.id)
    return order


def remove_line(order_id: int, line_id: int) -> Order:
    """Take a line off an open order; its copy goes back on the shelf."""
    with transaction.atomic():
        order = _locked(order_id)
        if order.status != OrderStatus.OPEN:
            raise SalesError(f"order {order.number} is {order.status}; lines come off open orders only")
        line = order.lines.filter(id=line_id, active=True).first()
        if line is None:
            raise SalesError(f"no line {line_id} on order {order.number}")
        copy = lock_copy(line.copy_id, (Status.RESERVED,), "take it off the order")
        line.delete()
        _release(copy)
        _reprice(order)
        log_event("order.line_removed", copy_id=copy.id, order_id=order.id, sku=copy.sku)
    return order


def _release(copy: Copy) -> None:
    set_status(copy, Status.IN_STOCK, hold_order=None, held_until=None)


# -- amounts ---------------------------------------------------------------------------------------
def _allocate(total: int, weights: list[int]) -> list[int]:
    """``total`` split in proportion to ``weights``, in whole cents, the remainder to the largest parts."""
    whole = sum(weights)
    if not total or not whole:
        return [0] * len(weights)
    shares = [total * w // whole for w in weights]
    ranked = sorted(range(len(weights)), key=lambda i: (-(total * weights[i] % whole), i))
    for i in ranked[: total - sum(shares)]:
        shares[i] += 1
    return shares


def _spread_tax(order: Order, lines: list[OrderLine], weights: list[int]) -> None:
    for line, tax in zip(lines, _allocate(order.tax_cents, weights), strict=True):
        if line.tax_cents != tax:
            line.tax_cents = tax
            line.save(update_fields=["tax_cents"])


def _reprice(order: Order) -> Order:
    """Subtotal from the active lines; for the till, the sales tax on it after discount; then the total."""
    lines = list(order.lines.filter(active=True).order_by("id"))
    order.subtotal_cents = sum(line.price_cents for line in lines)
    order.discount_cents = min(order.discount_cents, order.subtotal_cents)
    net = [line.price_cents - d for line, d in zip(lines, _allocate(order.discount_cents, [line.price_cents for line in lines]), strict=True)]
    if order.channel == Channel.STORE:
        order.tax_cents = (sum(net) * current().pos_tax_basis_points + 5000) // 10000
    _spread_tax(order, lines, net)
    order.total_cents = max(0, order.subtotal_cents - order.discount_cents + order.shipping_cents + order.tax_cents)
    order.updated_at = timezone.now()
    order.save(update_fields=["subtotal_cents", "discount_cents", "tax_cents", "total_cents", "updated_at"])
    return order


def recompute(order: Order) -> Order:
    return _reprice(order)


def set_discount(order_id: int, discount_cents: int) -> Order:
    if discount_cents < 0:
        raise SalesError("a discount cannot be negative")
    with transaction.atomic():
        order = _locked(order_id)
        if order.status != OrderStatus.OPEN:
            raise SalesError(f"order {order.number} is {order.status}; discounts go on open orders")
        if discount_cents > order.subtotal_cents:
            raise SalesError("a discount cannot be more than the subtotal")
        order.discount_cents = discount_cents
        _reprice(order)
        log_event("order.discounted", order_id=order.id, discount_cents=discount_cents)
    return order


def set_amounts(order: Order, *, shipping_cents: int | None = None, tax_cents: int | None = None,
                discount_cents: int | None = None) -> Order:
    """Amounts a channel decided (the web checkout's shipping and Stripe's tax, a marketplace's totals).
    Call inside ``atomic`` with the order locked. The till computes its own tax."""
    if order.channel == Channel.STORE and tax_cents is not None:
        raise SalesError("the till computes its own tax")
    for name, value in (("shipping_cents", shipping_cents), ("tax_cents", tax_cents), ("discount_cents", discount_cents)):
        if value is not None:
            if value < 0:
                raise SalesError(f"{name.removesuffix('_cents')} cannot be negative")
            setattr(order, name, value)
    if order.channel == Channel.STORE:
        return _reprice(order)
    lines = list(order.lines.filter(active=True).order_by("id"))
    order.subtotal_cents = sum(line.price_cents for line in lines)
    _spread_tax(order, lines, [line.price_cents for line in lines])
    order.total_cents = max(0, order.subtotal_cents - order.discount_cents + order.shipping_cents + order.tax_cents)
    order.updated_at = timezone.now()
    order.save(update_fields=["subtotal_cents", "discount_cents", "shipping_cents", "tax_cents", "total_cents", "updated_at"])
    return order


# -- money -----------------------------------------------------------------------------------------
def received_cents(order: Order) -> int:
    return order.payments.aggregate(s=Sum("amount_cents"))["s"] or 0


def refunded_cents(order: Order) -> int:
    return order.refunds.aggregate(s=Sum("amount_cents"))["s"] or 0


def paid_cents(order: Order) -> int:
    return received_cents(order) - refunded_cents(order)


def due_cents(order: Order) -> int:
    return max(0, order.total_cents - received_cents(order))


def settle_payment_status(order: Order) -> Order:
    received, refunded = received_cents(order), refunded_cents(order)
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


def record_payment(order_id: int, method: str, *, amount_cents: int | None = None, tendered_cents: int | None = None,
                   reference: str | None = None, received_at: datetime | None = None) -> Payment:
    """Money in. Cash: what was handed over, with the change worked out. A provider's reference is unique
    per method, so recording the same webhook twice returns the first payment."""
    if method not in PaymentMethod.values:
        raise SalesError(f"method must be one of: {', '.join(PaymentMethod.values)}")
    with transaction.atomic():
        order = _locked(order_id)
        if reference:
            existing = Payment.objects.filter(method=method, reference=reference).first()
            if existing is not None:
                if existing.order_id != order.id:
                    raise SalesError(f"payment {reference} already belongs to order {existing.order.number}")
                return existing
        if order.status == OrderStatus.CANCELLED:
            raise SalesError(f"order {order.number} is cancelled")
        due = due_cents(order)
        if due <= 0:
            raise SalesError(f"order {order.number} is paid")
        change = None
        if method == PaymentMethod.CASH:
            tendered = tendered_cents if tendered_cents is not None else amount_cents
            if tendered is None or tendered <= 0:
                raise SalesError("say how much cash was handed over")
            amount = min(tendered, due)
            change = tendered - amount
        else:
            amount = due if amount_cents is None else amount_cents
            tendered = None
            if amount <= 0:
                raise SalesError("a payment must be more than zero")
            if amount > due:
                raise SalesError(f"that is more than the {due / 100:.2f} due")
        payment = Payment.objects.create(order=order, method=method, amount_cents=amount, tendered_cents=tendered, change_cents=change,
                                         reference=reference or None, received_at=received_at or timezone.now(), recorded_by=_actor())
        settle_payment_status(order)
        log_event("order.paid", order_id=order.id, method=method, amount_cents=amount, change_cents=change, reference=reference)
    return payment


# -- placing, fulfilling, cancelling ----------------------------------------------------------------
def place(order_id: int, *, at: datetime | None = None, require_paid: bool = False) -> Order:
    """Commit an open order: its copies are sold. ``require_paid`` refuses an order with money still due."""
    when = at or timezone.now()
    with transaction.atomic():
        order = _locked(order_id)
        if order.status != OrderStatus.OPEN:
            raise SalesError(f"order {order.number} is {order.status}; only an open order can be placed")
        lines = list(order.lines.filter(active=True))
        if not lines:
            raise SalesError(f"order {order.number} has nothing on it")
        if require_paid and due_cents(order) > 0:
            raise SalesError(f"order {order.number} still has {due_cents(order) / 100:.2f} due")
        for line in lines:
            copy = lock_copy(line.copy_id, (Status.RESERVED,), "sell it")
            if copy.hold_order_id != order.id:
                raise SalesError(f"copy {copy.sku} is no longer held for order {order.number}")
            set_status(copy, Status.SOLD, sold_at=when, hold_order=None, held_until=None)
            log_event("copy.sold", book_id=copy.book_id, copy_id=copy.id, order_id=order.id, sku=copy.sku,
                      price_cents=line.price_cents, channel=order.channel, sale_id=line.id)
        order.status, order.placed_at, order.hold_expires_at, order.updated_at = OrderStatus.PLACED, when, None, timezone.now()
        order.save(update_fields=["status", "placed_at", "hold_expires_at", "updated_at"])
        settle_payment_status(order)
        log_event("order.placed", order_id=order.id, number=order.number, total_cents=order.total_cents)
    return order


def fulfil(order_id: int, *, carrier: str | None = None, service: str = "", tracking_number: str = "",
           cost_cents: int | None = None, at: datetime | None = None) -> Order:
    """The buyer has the books: handed over, picked up, or shipped (a shipment needs its carrier)."""
    when = at or timezone.now()
    with transaction.atomic():
        order = _locked(order_id)
        if order.status != OrderStatus.PLACED:
            raise SalesError(f"order {order.number} is {order.status}; only a placed order can be fulfilled")
        if order.fulfilment == Fulfilment.SHIP:
            if not carrier:
                raise SalesError("a shipment needs its carrier")
            Shipment.objects.create(order=order, carrier=carrier, service=service, tracking_number=tracking_number,
                                    cost_cents=cost_cents, shipped_at=when, created_by=_actor())
        order.status, order.fulfilled_at, order.updated_at = OrderStatus.FULFILLED, when, timezone.now()
        order.save(update_fields=["status", "fulfilled_at", "updated_at"])
        log_event("order.fulfilled", order_id=order.id, carrier=carrier, tracking_number=tracking_number or None)
        for trigger in FULFILMENT_TRIGGERS:
            transaction.on_commit(lambda t=trigger, oid=order.id: t(oid))
    return order


def complete(order_id: int) -> Order:
    """The till's last step: a fully paid ticket is placed and handed over at once."""
    with transaction.atomic():
        order = place(order_id, require_paid=True)
        if order.fulfilment == Fulfilment.CARRY_OUT:
            order = fulfil(order.id)
    return order


def cancel(order_id: int, *, reason: str) -> Order:
    """Call off an order that has not reached its buyer; its copies go back on the shelf. Money taken must be
    refunded first, so the books and the money always agree."""
    if not reason.strip():
        raise SalesError("say why the order is cancelled")
    with transaction.atomic():
        order = _locked(order_id)
        if order.status not in (OrderStatus.OPEN, OrderStatus.PLACED):
            raise SalesError(f"order {order.number} is {order.status}; it cannot be cancelled")
        if paid_cents(order) > 0:
            raise SalesError(f"order {order.number} has {paid_cents(order) / 100:.2f} paid; refund it first")
        for line in order.lines.filter(active=True):
            copy = lock_copy(line.copy_id, (Status.RESERVED, Status.SOLD), "put it back")
            if copy.status == Status.SOLD or copy.hold_order_id == order.id:
                set_status(copy, Status.IN_STOCK, hold_order=None, held_until=None, sold_at=None)
            line.active = False
            line.save(update_fields=["active"])
        order.status, order.cancelled_at, order.hold_expires_at, order.updated_at = OrderStatus.CANCELLED, timezone.now(), None, timezone.now()
        order.save(update_fields=["status", "cancelled_at", "hold_expires_at", "updated_at"])
        log_event("order.cancelled", order_id=order.id, reason=reason.strip())
    return order


def refund(order_id: int, *, amount_cents: int | None = None, method: str | None = None, line_ids: Iterable[int] = (),
           restock: bool = True, reason: str = "", reference: str | None = None) -> Refund:
    """Money back. With lines, those copies come back: on the shelf, or withdrawn when ``restock`` is false
    (damaged in the post). Without an amount, the lines' price and tax, or everything paid. A provider's
    reference is unique per method, so a refund webhook delivered twice records one refund."""
    with transaction.atomic():
        order = _locked(order_id)
        if reference and method:
            existing = Refund.objects.filter(method=method, reference=reference).first()
            if existing is not None:
                if existing.order_id != order.id:
                    raise SalesError(f"refund {reference} already belongs to order {existing.order.number}")
                return existing
        if order.status not in (OrderStatus.PLACED, OrderStatus.FULFILLED):
            raise SalesError(f"order {order.number} is {order.status}; refunds are for placed orders")
        ids = sorted({int(i) for i in line_ids})
        lines = list(order.lines.filter(id__in=ids, active=True, returned_at__isnull=True).order_by("id")) if ids else []
        if len(lines) != len(ids):
            raise SalesError(f"those lines are not all on order {order.number}, or have come back already")
        paid = paid_cents(order)
        amount = amount_cents if amount_cents is not None else (sum(line.price_cents + line.tax_cents for line in lines) if lines else paid)
        if amount <= 0:
            raise SalesError("a refund must be more than zero")
        if amount > paid:
            raise SalesError(f"that is more than the {paid / 100:.2f} paid")
        first = order.payments.order_by("id").first()
        how = method or (first.method if first else PaymentMethod.OTHER)
        if how not in PaymentMethod.values:
            raise SalesError(f"method must be one of: {', '.join(PaymentMethod.values)}")
        provider = REFUND_PROVIDERS.get(how) if not reference else None
        if provider is not None:
            try:
                reference = provider(order, amount, reason)
            except Exception as exc:   # noqa: BLE001 - whatever the provider raised, no money moved and nothing is recorded
                raise SalesError(f"the refund could not be made through {how}: {exc}") from exc
        made = Refund.objects.create(order=order, amount_cents=amount, method=how, reference=reference or None, reason=reason,
                                     line_ids=[line.id for line in lines], created_by=_actor())
        now = timezone.now()
        for line, share in zip(lines, _allocate(amount, [line.price_cents + line.tax_cents for line in lines]), strict=True):
            copy = lock_copy(line.copy_id, (Status.SOLD,), "take it back")
            line.active, line.returned_at, line.refund_cents = False, now, line.refund_cents + share
            line.save(update_fields=["active", "returned_at", "refund_cents"])
            set_status(copy, Status.IN_STOCK if restock else Status.WITHDRAWN, sold_at=None)
            log_event("copy.returned", book_id=copy.book_id, copy_id=copy.id, order_id=order.id, sku=copy.sku, sale_id=line.id,
                      restocked=restock)
        settle_payment_status(order)
        log_event("order.refunded", order_id=order.id, amount_cents=amount, method=how, reason=reason or None, reference=reference)
    return made


def release_expired_holds(now: datetime | None = None) -> dict[str, int]:
    """Open orders whose hold ran out give their copies back. One that took money is flagged for a person
    instead: something paid for it, and a person should look."""
    now = now or timezone.now()
    released = flagged = 0
    for order_id in Order.objects.filter(status=OrderStatus.OPEN, hold_expires_at__lt=now).values_list("id", flat=True):
        with transaction.atomic():
            order = _locked(order_id)
            if order.status != OrderStatus.OPEN or not order.hold_expires_at or order.hold_expires_at >= now:
                continue
            if received_cents(order) > 0:
                if not order.needs_attention:
                    flag(order, "its hold ran out with money taken")
                    flagged += 1
                continue
            cancel(order.id, reason="hold expired")
            released += 1
    return {"released": released, "flagged": flagged}


def flag(order: Order, reason: str) -> Order:
    """Mark an order for a person (a channel sold a copy that had gone, a hold ran out after payment)."""
    order.needs_attention, order.attention_reason = True, reason
    order.save(update_fields=["needs_attention", "attention_reason"])
    log_event("order.flagged", order_id=order.id, reason=reason)
    return order


def resolve(order_id: int, note: str = "") -> Order:
    with transaction.atomic():
        order = _locked(order_id)
        order.needs_attention, order.attention_reason = False, ""
        if note:
            order.note = f"{order.note}\n{note}".strip()
        order.save(update_fields=["needs_attention", "attention_reason", "note"])
        log_event("order.resolved", order_id=order.id, note=note or None)
    return order


# -- the parity paths: a sale in one step, and a return by copy ------------------------------------
def quick_sale(ref: int | str, *, price_cents: int | None = None, channel: str = Channel.STORE, sold_at: datetime | None = None,
               payment_method: str | None = None, reference: str | None = None) -> Order:
    """Sell one copy at once: an order of one line, placed, paid and handed over. This is ``bookstore sell``
    and ``POST /copies/{sku}/sell``; the till builds an order line by line instead. A quick sale charges no
    tax: the price given is what was paid."""
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "sell it")
        if copy.hold_order_id:
            raise SalesError(f"copy {copy.sku} is held for order {copy.hold_order.number}")
        price = copy.price_cents if price_cents is None else price_cents
        if price is None:
            raise SalesError(f"copy {copy.sku} has no price; give one")
        if price < 0:
            raise SalesError("price cannot be negative")
        order = new_order(channel, fulfilment=Fulfilment.CARRY_OUT, status=OrderStatus.OPEN)
        add_line(order, copy, price)
        set_status(copy, Status.RESERVED, hold_order=order)
        order.subtotal_cents = order.total_cents = price
        order.save(update_fields=["subtotal_cents", "total_cents"])
        if price > 0:
            record_payment(order.id, payment_method or CHANNEL_PAYMENT.get(channel, PaymentMethod.OTHER), amount_cents=price,
                           reference=reference, received_at=sold_at)
        place(order.id, at=sold_at)
        order = fulfil(order.id, at=sold_at)
    return order


def return_copy(ref: int | str, *, refund_money: bool = True, method: str | None = None, reason: str = "",
                restock: bool = True) -> OrderLine | None:
    """A sold copy comes back: its line is returned and, by default, its price refunded the way it was paid."""
    with transaction.atomic():
        copy = lock_copy(ref, (Status.SOLD,), "take it back")
        line = OrderLine.objects.filter(copy=copy, active=True, returned_at__isnull=True).select_related("order").order_by("-id").first()
        if line is None:   # sold by hand before orders existed: just put it back
            set_status(copy, Status.IN_STOCK, sold_at=None)
            log_event("copy.returned", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku)
            return None
        order = line.order
        owed = min(line.price_cents + line.tax_cents, paid_cents(order))
        if refund_money and owed > 0:
            refund(order.id, line_ids=[line.id], amount_cents=owed, method=method, reason=reason or "returned", restock=restock)
        else:
            line.active, line.returned_at = False, timezone.now()
            line.save(update_fields=["active", "returned_at"])
            set_status(copy, Status.IN_STOCK if restock else Status.WITHDRAWN, sold_at=None)
            log_event("copy.returned", book_id=copy.book_id, copy_id=copy.id, order_id=order.id, sku=copy.sku, sale_id=line.id)
        line.refresh_from_db()
    return line


# -- reading ---------------------------------------------------------------------------------------
def order_dict(order: Order, *, lines: bool = True) -> dict[str, Any]:
    data = {
        "id": order.id, "number": order.number, "channel": order.channel, "external_id": order.external_id, "status": order.status,
        "payment_status": order.payment_status, "fulfilment": order.fulfilment, "customer_id": order.customer_id,
        "email": order.email, "name": order.name, "phone": order.phone, "currency": order.currency,
        "subtotal_cents": order.subtotal_cents, "discount_cents": order.discount_cents, "shipping_cents": order.shipping_cents,
        "tax_cents": order.tax_cents, "total_cents": order.total_cents, "paid_cents": paid_cents(order), "due_cents": due_cents(order),
        "needs_attention": order.needs_attention, "attention_reason": order.attention_reason, "note": order.note,
        "shipping_address": order.shipping_address, "created_at": iso(order.created_at), "placed_at": iso(order.placed_at),
        "paid_at": iso(order.paid_at), "fulfilled_at": iso(order.fulfilled_at), "cancelled_at": iso(order.cancelled_at),
        "hold_expires_at": iso(order.hold_expires_at), "created_by": getattr(order.created_by, "email", None),
    }
    if lines:
        data["lines"] = [{"id": line.id, "copy_id": line.copy_id, "book_id": line.book_id, "sku": line.sku, "title": line.title,
                          "condition": line.copy.condition, "price_cents": line.price_cents, "cost_cents": line.cost_cents,
                          "tax_cents": line.tax_cents, "active": line.active, "returned_at": iso(line.returned_at),
                          "refund_cents": line.refund_cents}
                         for line in order.lines.select_related("copy").order_by("id")]
        data["payments"] = [{"id": p.id, "method": p.method, "amount_cents": p.amount_cents, "tendered_cents": p.tendered_cents,
                             "change_cents": p.change_cents, "reference": p.reference, "received_at": iso(p.received_at)}
                            for p in order.payments.order_by("id")]
        data["refunds"] = [{"id": r.id, "method": r.method, "amount_cents": r.amount_cents, "reference": r.reference,
                            "reason": r.reason, "line_ids": r.line_ids, "created_at": iso(r.created_at)} for r in order.refunds.order_by("id")]
        data["shipments"] = [{"id": s.id, "carrier": s.carrier, "service": s.service, "tracking_number": s.tracking_number,
                              "cost_cents": s.cost_cents, "shipped_at": iso(s.shipped_at)} for s in order.shipments.order_by("id")]
    return data


def list_orders(*, status: str | None = None, channel: str | None = None, needs_attention: bool | None = None,
                after_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Newest first; the cursor is the last id seen."""
    query = Order.objects.select_related("created_by").order_by("-id")
    if status:
        if status not in OrderStatus.values:
            raise SalesError(f"status must be one of: {', '.join(OrderStatus.values)}")
        query = query.filter(status=status)
    if channel:
        if channel not in Channel.values:
            raise SalesError(f"channel must be one of: {', '.join(Channel.values)}")
        query = query.filter(channel=channel)
    if needs_attention is not None:
        query = query.filter(needs_attention=needs_attention)
    if after_id:
        query = query.filter(id__lt=after_id)
    return [order_dict(o, lines=False) for o in query[:limit]]


def till_lookup(code: str) -> list[dict[str, Any]]:
    """What a scan at the till finds: the copy with this SKU, or the copies on the shelf of the book with
    this ISBN (its own or a confirmed edition's)."""
    from ..catalog.models import Book
    from ..core import isbn as isbnlib
    from ..inventory.services import copy_dict

    code = (code or "").strip()
    if not code:
        return []
    copy = Copy.objects.select_related("book", "location").filter(sku__iexact=code).first()
    if copy is not None:
        return [copy_dict(copy)]
    isbn13 = isbnlib.normalize(code)
    if not isbn13:
        return []
    book_ids = set(Book.objects.filter(isbn13=isbn13).values_list("id", flat=True))
    book_ids |= set(Book.objects.filter(editions__isbn13=isbn13, editions__confirmed=True).values_list("id", flat=True))
    copies = Copy.objects.select_related("book", "location").filter(book_id__in=book_ids, status__in=(Status.IN_STOCK, Status.RESERVED)).order_by("id")
    return [copy_dict(c) for c in copies]


def receipt(order_id: int | str) -> dict[str, Any]:
    order = get_order(order_id)
    settings = current()
    data = order_dict(order)
    data["shop"] = {"address": list(settings.shop_address), "phone": settings.shop_phone, "note": settings.receipt_note}
    data["change_cents"] = sum(p["change_cents"] or 0 for p in data["payments"])
    return data
