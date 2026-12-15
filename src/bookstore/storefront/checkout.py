"""Checkout on Stripe, for the web store (the channel ``web``).

A checkout is an order like any other channel's, built with ``sales.services``:

1. ``begin`` opens a web order, holds each copy in the cart on it (``add_copy``: a copy that has gone sends
   the buyer back to the cart, and what was held is let go), then opens a Stripe Checkout Session for it
   and sends the buyer to Stripe's page. Card details never reach the shop. The order holds its copies a
   little longer than the session lives (``GRACE_MINUTES``), so a payment made in the last minute still
   finds its books.
2. Stripe tells the shop what happened by webhook (``handle_event``), each event handled once
   (``StripeEvent``): a paid session sets the order's shipping, tax and address from Stripe, records the
   payment and places the order; an expired one cancels it and its copies go back on the shelf; a refund
   made on Stripe is recorded. A payment that arrives for an order that was cancelled meanwhile, or whose
   copy has gone, is kept (in ``StripeEvent`` and, where the order allows, as a payment) and the order is
   flagged for a person: the shop decides whether to refund or to sell by hand.
3. A refund a person makes on a web order goes back through Stripe first (``stripe_refund``, registered as
   ``sales.services.REFUND_PROVIDERS["stripe"]``); if Stripe refuses, nothing is refunded.

The success page reads the order, not Stripe's redirect: a buyer who closes the tab still gets their books.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import stripe
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.utils import timezone

from ..conf import current
from ..core.audit import log_event
from ..core.errors import DomainError
from ..inventory.models import Status
from ..sales import services as sales
from ..sales.models import Channel, Customer, Fulfilment, Order, OrderStatus, Payment, PaymentMethod, Refund
from . import cart as carts
from .models import ShippingRate, StripeEvent

log = logging.getLogger("bookstore.storefront")
STRIPE_MIN_MINUTES = 30       # Stripe's shortest Checkout Session
STRIPE_MAX_MINUTES = 23 * 60  # and, with room to spare, its longest (24 hours)
GRACE_MINUTES = 5
STRIPE_OPTIONS_MAX = 5        # Stripe Checkout offers at most five shipping options


class CheckoutError(Exception):
    """Checkout cannot go on; the message is for the buyer, in plain words."""


def _key() -> str:
    key = current().stripe_secret_key
    if not key:
        raise CheckoutError("Checkout is not open yet.")
    return key


# ---------------------------------------------------------------- shipping

def shipping_rates(country: str) -> list[ShippingRate]:
    return [rate for rate in ShippingRate.objects.filter(active=True) if rate.serves(country)][:STRIPE_OPTIONS_MAX]


def shipping_options(rates: list[ShippingRate], books: int, currency: str, *, tax: bool) -> list[dict[str, Any]]:
    """The rates as Stripe's ``shipping_options``, each priced for this many books."""
    options = []
    for rate in rates:
        data: dict[str, Any] = {"type": "fixed_amount", "display_name": rate.name[:100],
                                "fixed_amount": {"amount": rate.amount_for(books), "currency": currency.lower()},
                                "metadata": {"rate_id": str(rate.id)}}
        if rate.min_days or rate.max_days:
            data["delivery_estimate"] = {k: {"unit": "business_day", "value": v}
                                         for k, v in (("minimum", rate.min_days), ("maximum", rate.max_days)) if v}
        if tax:
            data["tax_behavior"] = "exclusive"
        options.append({"shipping_rate_data": data})
    return options


# ---------------------------------------------------------------- beginning a checkout

def _stripe_id(value: Any) -> str | None:
    """An id from a field Stripe may send as an id or as the object."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None


def release_pending(request: HttpRequest) -> None:
    """Let go of this session's earlier checkout, if it was never paid: its Stripe page is closed first, so
    no payment can arrive for an order the shop has cancelled."""
    order_id = carts.pending_order_id(request)
    if order_id is None:
        request.session.pop(carts.PENDING, None)
        return
    order = Order.objects.get(id=order_id)
    if sales.received_cents(order) > 0:
        request.session.pop(carts.PENDING, None)
        return
    if order.checkout_ref:
        try:
            stripe.checkout.Session.expire(order.checkout_ref, api_key=_key())
        except stripe.InvalidRequestError:
            status = getattr(stripe.checkout.Session.retrieve(order.checkout_ref, api_key=_key()), "status", None)
            if status == "complete":   # bought: its books leave the cart, and the webhook will place it
                carts.drop(request, list(order.lines.values_list("sku", flat=True)))
                request.session.pop(carts.PENDING, None)
                raise CheckoutError(f"Your earlier checkout was paid: that is order {order.number}.") from None
            if status != "expired":   # still open: cancelling now could leave a payment with no order
                raise CheckoutError("Payment could not be started. Please try again in a moment.") from None
        except stripe.StripeError as exc:
            log.warning("could not close an earlier checkout", extra={"order_id": order.id, "error": type(exc).__name__})
            raise CheckoutError("Payment could not be started. Please try again in a moment.") from exc
    request.session.pop(carts.PENDING, None)
    try:
        sales.cancel(order.id, reason="checkout started again")
    except DomainError:
        pass   # it changed meanwhile (paid, or let go when its hold ran out)


def begin(request: HttpRequest) -> str:
    """Open a web order holding the cart's copies and a Stripe Checkout Session for it; returns the URL of
    Stripe's payment page. Raises ``CheckoutError`` with a message for the buyer."""
    settings = current()
    key = _key()
    found = carts.contents(request)
    if found["gone"]:
        raise CheckoutError(" ".join(f"{title} is no longer available, so it was taken out of your cart." for title in found["gone"]))
    if not found["lines"]:
        raise CheckoutError("Your cart is empty.")
    country = found["country"]
    rates = shipping_rates(country)
    if not rates:
        raise CheckoutError(f"The shop cannot ship to {country} yet.")
    release_pending(request)
    window = min(max(settings.checkout_hold_minutes, STRIPE_MIN_MINUTES), STRIPE_MAX_MINUTES)
    user = request.user if request.user.is_authenticated else None
    order = sales.open_order(Channel.WEB, fulfilment=Fulfilment.SHIP, email=user.email if user else None,
                             name=getattr(user, "name", "") if user else "", hold_minutes=window + GRACE_MINUTES + 2)
    if user is not None and order.customer_id and not Customer.objects.filter(user=user).exists():
        Customer.objects.filter(id=order.customer_id, user__isnull=True).update(user=user)   # one customer record per account
    current_sku = None
    try:
        for line in found["lines"]:
            current_sku = line["sku"]
            sales.add_copy(order.id, current_sku)
    except DomainError as exc:
        sales.cancel(order.id, reason="checkout: a copy had gone")
        carts.drop(request, [current_sku])
        title = next((line["title"] for line in found["lines"] if line["sku"] == current_sku), "A book")
        log.info("checkout copy gone", extra={"order_id": order.id, "sku": current_sku, "reason": str(exc)})
        raise CheckoutError(f"{title} is no longer available, so it was taken out of your cart.") from exc
    order.refresh_from_db()
    tax = settings.stripe_tax
    currency = order.currency.lower()
    lines = list(order.lines.filter(active=True).select_related("copy").order_by("id"))
    offered = shipping_options(rates, len(lines), currency, tax=tax)
    params: dict[str, Any] = {
        "mode": "payment",
        "payment_method_types": ["card"],     # paid at once: a bank debit could settle after the hold
        "line_items": [{"quantity": 1, "price_data": {
            "currency": currency, "unit_amount": line.price_cents, **({"tax_behavior": "exclusive"} if tax else {}),
            "product_data": {"name": line.title[:250], "description": f"{line.copy.get_condition_display()} · {line.sku}",
                             "metadata": {"sku": line.sku, "book_id": str(line.book_id)}}}} for line in lines],
        "shipping_address_collection": {"allowed_countries": [country]},
        "shipping_options": offered,
        "client_reference_id": order.number,
        "metadata": {"order_id": str(order.id), "order_number": order.number},
        "payment_intent_data": {"metadata": {"order_id": str(order.id), "order_number": order.number}},
        "expires_at": int(time.time()) + window * 60 + 60,
        "success_url": f"{settings.site_url}/checkout/success/?session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{settings.site_url}/cart/?checkout=cancelled",
    }
    if tax:
        params["automatic_tax"] = {"enabled": True}
    if user is not None:
        params["customer_email"] = user.email
    try:
        session = stripe.checkout.Session.create(api_key=key, idempotency_key=f"bookstore-checkout-{order.id}", **params)
    except stripe.StripeError as exc:
        log.warning("stripe refused a checkout", extra={"order_id": order.id, "error": type(exc).__name__})
        sales.cancel(order.id, reason="checkout: Stripe did not open the payment page")
        raise CheckoutError("Payment could not be started. Please try again in a moment.") from exc
    with transaction.atomic():
        Order.objects.filter(id=order.id).update(
            checkout_ref=session.id, updated_at=timezone.now(),
            channel_data={"stripe_session": session.id, "skus": [line.sku for line in lines], "shipping_options": [
                {"rate_id": rate.id, "name": rate.name, "amount_cents": rate.amount_for(len(lines))} for rate in rates]})
        log_event("order.checkout_started", order_id=order.id, session=session.id, lines=len(lines))
    request.session[carts.PENDING] = order.id
    return session.url


def success(request: HttpRequest, session_id: str) -> Order | None:
    """The order a finished payment page names; this session's cart lets go of its books once it is paid."""
    order = Order.objects.filter(checkout_ref=session_id, channel=Channel.WEB).first() if session_id else None
    if order is not None and request.session.get(carts.PENDING) == order.id and order.status != OrderStatus.OPEN:
        carts.drop(request, list(order.lines.values_list("sku", flat=True)))
        request.session.pop(carts.PENDING, None)
    return order


# ---------------------------------------------------------------- what Stripe tells the shop

def handle_event(event: dict[str, Any]) -> str:
    """Apply a verified Stripe event once. Returns what came of it. Everything happens in one transaction
    with the event's record, so a failure leaves nothing behind and Stripe's retry starts clean."""
    handler = HANDLERS.get(event.get("type"))
    if handler is None:
        return "ignored"
    with transaction.atomic():
        try:
            with transaction.atomic():
                record = StripeEvent.objects.create(event_id=str(event["id"])[:255], type=event["type"])
        except IntegrityError:
            return "duplicate"
        record.outcome = handler(event["data"]["object"], record) or ""
        record.save()
    return record.outcome


def _session_order(obj: dict[str, Any]) -> Order | None:
    """The web order a Checkout Session was made for, locked."""
    orders = Order.objects.select_for_update().filter(channel=Channel.WEB)
    order_id = str((obj.get("metadata") or {}).get("order_id") or "")
    order = orders.filter(id=int(order_id)).first() if order_id.isdigit() else None
    if order is None and obj.get("id"):
        order = orders.filter(checkout_ref=obj["id"]).first()
    return order


def _flag(order: Order, reason: str) -> None:
    order.refresh_from_db(fields=["needs_attention", "attention_reason"])
    reason = f"{order.attention_reason} {reason}".strip() if order.needs_attention else reason
    sales.flag(order, reason)


def _address(obj: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The buyer and where to send the books, wherever this API version puts them."""
    shipping = (obj.get("collected_information") or {}).get("shipping_details") or obj.get("shipping_details") or {}
    return obj.get("customer_details") or {}, shipping


def _take_details(order: Order, obj: dict[str, Any]) -> None:
    buyer, shipping = _address(obj)
    email = (buyer.get("email") or order.email or "")[:254] or None
    name = (shipping.get("name") or buyer.get("name") or order.name or "")[:200]
    order.email, order.name, order.phone = email, name, (buyer.get("phone") or order.phone or "")[:40]
    where = shipping.get("address") or {}
    if where:
        order.shipping_address = {"name": name, "line1": where.get("line1") or "", "line2": where.get("line2") or "",
                                  "city": where.get("city") or "", "region": where.get("state") or "",
                                  "postal_code": where.get("postal_code") or "", "country": where.get("country") or ""}
    if email and order.customer_id is None:
        order.customer = sales.find_customer(email, name=name, phone=order.phone)
    order.updated_at = timezone.now()
    order.save(update_fields=["email", "name", "phone", "shipping_address", "customer", "updated_at"])


def _chosen_shipping(order: Order, shipping_cents: int) -> None:
    options = (order.channel_data or {}).get("shipping_options") or []
    chosen = [o for o in options if o.get("amount_cents") == shipping_cents]
    if len(chosen) == 1:
        Order.objects.filter(id=order.id).update(channel_data={**(order.channel_data or {}), "shipping": chosen[0]})


def _paid(obj: dict[str, Any], record: StripeEvent) -> str:
    if obj.get("payment_status") not in ("paid", "no_payment_required"):
        return "awaiting payment"   # a delayed method: async_payment_succeeded follows
    amount = int(obj.get("amount_total") or 0)
    reference = _stripe_id(obj.get("payment_intent")) or str(obj.get("id"))
    order = _session_order(obj)
    record.order, record.reference, record.amount_cents = order, reference, amount
    if order is None:
        record.note = "A paid Checkout Session for no order in this shop: refund it on Stripe, or sell the books by hand."
        log.warning("stripe payment for no order", extra={"event": record.event_id})
        return "flagged"
    if Payment.objects.filter(method=PaymentMethod.STRIPE, reference=reference).exists():
        return "already recorded"
    if order.checkout_ref is None:
        Order.objects.filter(id=order.id).update(checkout_ref=obj.get("id"))
    _take_details(order, obj)
    if order.status != OrderStatus.OPEN:
        _flag(order, f"Stripe took {amount / 100:.2f} ({reference}) after the order was {order.status}: "
                     "refund it on Stripe, or sell the books by hand if they are still here.")
        record.note = "paid after the order closed"
        return "flagged"
    lines = list(order.lines.filter(active=True).select_related("copy"))
    held = {line.sku for line in lines if line.copy.status == Status.RESERVED and line.copy.hold_order_id == order.id}
    paid_for = (order.channel_data or {}).get("skus") or [line.sku for line in lines]   # what the payment page showed
    gone = [sku for sku in paid_for if sku not in held]
    totals = obj.get("total_details") or {}
    shipping_cents = int(totals.get("amount_shipping") or (obj.get("shipping_cost") or {}).get("amount_subtotal") or 0)
    sales.set_amounts(order, shipping_cents=shipping_cents, tax_cents=int(totals.get("amount_tax") or 0),
                      discount_cents=int(totals.get("amount_discount") or 0))
    _chosen_shipping(order, shipping_cents)
    due = sales.due_cents(order)
    if amount and due:
        sales.record_payment(order.id, PaymentMethod.STRIPE, amount_cents=min(amount, due), reference=reference)
    order.refresh_from_db()
    if amount != order.total_cents:
        _flag(order, f"Stripe took {amount / 100:.2f} but the order comes to {order.total_cents / 100:.2f}.")
    if gone or not lines:
        _flag(order, f"Paid, but {', '.join(gone) or 'nothing'} is no longer held for it: refund the buyer or find the books.")
        return "flagged"
    try:
        with transaction.atomic():
            sales.place(order.id)
    except DomainError as exc:
        # The reason a person reads says what happened; the error's own words go to the log.
        log.warning("order %s was paid but could not be placed: %s", order.number, exc, extra={"order_id": order.id})
        _flag(order, "Paid, but it could not be placed (the log has why): refund the buyer or find the books.")
        return "flagged"
    order_id = order.id
    transaction.on_commit(lambda: _queue_email(order_id, "confirmation"))
    return "placed"


def _expired(obj: dict[str, Any], record: StripeEvent) -> str:
    order = _session_order(obj)
    record.order, record.reference = order, str(obj.get("id") or "")
    if order is None or order.status != OrderStatus.OPEN:
        return "nothing to cancel"
    if sales.received_cents(order) > 0:
        return "kept: money was taken"
    sales.cancel(order.id, reason="checkout expired" if obj.get("status") == "expired" else "payment failed")
    return "cancelled"


def _refunded(obj: dict[str, Any], record: StripeEvent) -> str:
    """A charge was refunded, here (the refund is on record already) or on Stripe's Dashboard (record it,
    money only, and flag the order: whether the books came back is for a person to say)."""
    reference = _stripe_id(obj.get("payment_intent"))
    payment = Payment.objects.filter(method=PaymentMethod.STRIPE, reference=reference).first() if reference else None
    record.reference = reference or ""
    if payment is None:
        return "no such payment"
    order = Order.objects.select_for_update().get(id=payment.order_id)
    record.order = order
    refunds = (obj.get("refunds") or {}).get("data")
    if refunds is None:
        refunds = [r.to_dict() for r in stripe.Refund.list(payment_intent=reference, limit=100, api_key=_key()).auto_paging_iter()]
    added = 0
    for refund in refunds:
        if refund.get("status") not in ("succeeded", "pending") or Refund.objects.filter(method=PaymentMethod.STRIPE, reference=refund["id"]).exists():
            continue
        amount = int(refund.get("amount") or 0)
        try:
            with transaction.atomic():
                sales.refund(order.id, amount_cents=amount, method=PaymentMethod.STRIPE, reference=refund["id"], reason="refunded on Stripe")
        except DomainError as exc:
            log.warning("a Stripe refund of order %s could not be recorded: %s", order.number, exc, extra={"order_id": order.id})
            _flag(order, f"Stripe refunded {amount / 100:.2f} ({refund['id']}) but it could not be recorded (the log has why).")
            continue
        _flag(order, f"Refunded {amount / 100:.2f} on Stripe ({refund['id']}): if the books came back, return them to stock.")
        added += 1
    record.amount_cents = int(obj.get("amount_refunded") or 0)
    return f"recorded {added}" if added else "already recorded"


HANDLERS = {
    "checkout.session.completed": _paid,
    "checkout.session.async_payment_succeeded": _paid,
    "checkout.session.expired": _expired,
    "checkout.session.async_payment_failed": _expired,
    "charge.refunded": _refunded,
}


# ---------------------------------------------------------------- the hooks into sales

def stripe_refund(order: Order, amount_cents: int, reason: str) -> str:
    """Give ``amount_cents`` of a web order back through Stripe; returns Stripe's refund id. The idempotency
    key names the order's refund count and amount, so a retried request is never a second refund."""
    payment = order.payments.filter(method=PaymentMethod.STRIPE, reference__isnull=False).order_by("id").first()
    if payment is None:
        raise CheckoutError(f"order {order.number} has no Stripe payment to refund")
    made = stripe.Refund.create(api_key=_key(), payment_intent=payment.reference, amount=amount_cents,
                                metadata={"order_id": str(order.id), "order_number": order.number, "reason": (reason or "")[:400]},
                                idempotency_key=f"bookstore-refund-{order.id}-{order.refunds.count()}-{amount_cents}")
    return made.id


def _queue_email(order_id: int, kind: str) -> None:
    from . import tasks

    try:
        tasks.order_email.delay(order_id, kind)
    except Exception:   # noqa: BLE001 - the order stands whether or not its email could be queued
        log.exception("order email not queued", extra={"order_id": order_id, "kind": kind})


def shipped(order_id: int) -> None:
    """``sales.services.FULFILMENT_TRIGGERS``: a web order that was shipped emails its buyer."""
    order = Order.objects.filter(id=order_id).values("channel", "fulfilment", "email").first()
    if order and order["channel"] == Channel.WEB and order["fulfilment"] == Fulfilment.SHIP and order["email"]:
        _queue_email(order_id, "shipped")
