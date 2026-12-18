"""The web store's money: the cart, checkout on Stripe (the order holds its copies, the session carries the
shop's shipping rates and the order's numbers), the webhook (verified, applied once, flags what it cannot
apply), refunds a person makes going back through Stripe first, the order emails, and the want list."""

# ruff: noqa: F811 - the fixtures imported below are named again by the tests that use them
from __future__ import annotations

import time

import pytest
from django.utils import timezone

from bookstore.inventory import services as inventory
from bookstore.inventory.models import Copy
from bookstore.sales import services as sales
from bookstore.sales.models import Order, Payment, Refund
from bookstore.storefront import emails
from bookstore.storefront.models import StripeEvent, WantedBook

from .fixtures_storefront import WEBHOOK_SECRET, deliver, session_event, store, stripe_on  # noqa: F401


@pytest.fixture
def run_on_commit(django_capture_on_commit_callbacks):
    """Run what services leave for after commit (emails, the want list), as a real request's commit would."""
    def run(action):
        with django_capture_on_commit_callbacks(execute=True):
            return action()

    return run


def in_cart(client, *skus):
    for sku in skus:
        client.post("/cart/add/", {"sku": sku})


def checked_out(client, stripe_on, *skus):
    in_cart(client, *skus)
    response = client.post("/checkout/")
    assert response.status_code == 303, response.content
    session = stripe_on.sessions[-1]
    return Order.objects.get(checkout_ref=session["id"]), session, response


# ---------------------------------------------------------------- the cart

def test_without_stripe_keys_checkout_is_closed(client, store):
    assert client.post("/cart/add/", {"sku": store["a"]}).status_code == 303
    html = client.get("/cart/").content.decode()
    assert "Checkout is not open yet." in html and store["a"] not in html
    assert client.post("/checkout/").status_code == 503 and not Order.objects.filter(channel="web").exists()
    assert "Add to cart" not in client.get(f"/books/{store['emma']}/emma/").content.decode()


def test_the_cart_adds_removes_and_drops_a_copy_that_has_gone(client, store, stripe_on):
    assert "Add to cart" in client.get(f"/books/{store['emma']}/emma/").content.decode()
    in_cart(client, store["a"], store["b"], store["a"], store["w"], "no-such-sku")
    html = client.get("/cart/").content.decode()
    assert store["a"] in html and store["b"] in html and store["w"] not in html and "$25.00" in html and "Cart (2" in html
    client.post("/cart/remove/", {"sku": store["b"]})
    assert store["b"] not in client.get("/cart/").content.decode()
    in_cart(client, store["b"])
    inventory.sell(store["b"])                                     # sold at the till meanwhile
    html = client.get("/cart/").content.decode()
    assert "Emma is no longer available, so it was taken out of your cart." in html and store["b"] not in html
    assert Copy.objects.get(sku=store["a"]).status == "in_stock"   # a cart holds nothing


# ---------------------------------------------------------------- checkout

def test_checkout_holds_the_copies_and_opens_a_stripe_session(client, store, stripe_on, settings, django_user_model):
    settings.SHOP = settings.SHOP.override(stripe_tax=True)
    reader = django_user_model.objects.create_user("reader@example.com", "a long test password")
    client.force_login(reader)
    before = int(time.time())
    order, session, response = checked_out(client, stripe_on, store["a"], store["b"])
    assert response["Location"] == f"https://checkout.stripe.com/c/pay/{session['id']}"
    assert order.number.startswith("W-") and order.status == "open" and order.channel == "web" and order.fulfilment == "ship"
    assert set(Copy.objects.filter(sku__in=[store["a"], store["b"]]).values_list("status", "hold_order_id")) == {("reserved", order.id)}
    assert order.hold_expires_at > timezone.now() + timezone.timedelta(minutes=30)
    assert session["mode"] == "payment" and session["api_key"] == "sk_test_123" and session["idempotency_key"] == f"bookstore-checkout-{order.id}"
    assert [(line["price_data"]["unit_amount"], line["price_data"]["tax_behavior"]) for line in session["line_items"]] == [(1250, "exclusive")] * 2
    assert session["shipping_address_collection"] == {"allowed_countries": ["US"]}
    offered = [(o["shipping_rate_data"]["display_name"], o["shipping_rate_data"]["fixed_amount"]["amount"]) for o in session["shipping_options"]]
    assert offered == [("Media Mail", 600), ("Priority", 900)]   # 4.00 + 1.00 a book; Canada Post is for CA
    assert session["shipping_options"][0]["shipping_rate_data"]["delivery_estimate"]["maximum"] == {"unit": "business_day", "value": 8}
    assert session["automatic_tax"] == {"enabled": True} and session["customer_email"] == "reader@example.com"
    assert session["client_reference_id"] == order.number and session["metadata"] == {"order_id": str(order.id), "order_number": order.number}
    assert before + 30 * 60 <= session["expires_at"] <= order.hold_expires_at.timestamp()
    assert session["success_url"] == "https://shop.example/checkout/success/?session_id={CHECKOUT_SESSION_ID}"
    assert session["cancel_url"].startswith("https://shop.example/cart/")
    assert order.customer.user_id == reader.id


def test_checking_out_again_closes_the_earlier_session_first(client, store, stripe_on):
    first, session, _ = checked_out(client, stripe_on, store["a"])
    second, again, _ = checked_out(client, stripe_on)
    assert stripe_on.expired == [session["id"]] and Order.objects.get(id=first.id).status == "cancelled"
    assert Copy.objects.get(sku=store["a"]).hold_order_id == second.id


def test_an_earlier_checkout_that_was_paid_is_never_cancelled(client, store, stripe_on):
    first, session, _ = checked_out(client, stripe_on, store["a"])
    stripe_on.status[session["id"]] = "complete"                                # paid; Stripe's message not here yet
    response = client.post("/checkout/", follow=True)
    assert f"Your earlier checkout was paid: that is order {first.number}.".encode() in response.content
    assert Order.objects.get(id=first.id).status == "open" and len(stripe_on.sessions) == 1
    assert client.get("/checkout/success/?session_id=not-a-session").status_code == 404


def test_a_copy_gone_before_checkout_sends_the_buyer_back(client, store, stripe_on):
    in_cart(client, store["a"], store["b"])
    inventory.sell(store["b"])
    response = client.post("/checkout/", follow=True)
    assert b"Emma is no longer available, so it was taken out of your cart." in response.content
    assert not Order.objects.filter(channel="web").exists() and stripe_on.sessions == []


def test_a_copy_lost_while_holding_releases_what_was_held(client, store, stripe_on, monkeypatch):
    in_cart(client, store["a"], store["b"])
    real = sales.add_copy

    def race(order_id, ref, **kw):   # the till sells the second copy between the cart check and the hold
        if ref == store["b"]:
            inventory.sell(store["b"])
        return real(order_id, ref, **kw)

    monkeypatch.setattr(sales, "add_copy", race)
    response = client.post("/checkout/", follow=True)
    assert b"Emma is no longer available" in response.content
    order = Order.objects.get(channel="web")
    assert order.status == "cancelled" and Copy.objects.get(sku=store["a"]).status == "in_stock" and stripe_on.sessions == []


def test_when_stripe_will_not_open_the_page_the_copies_go_back(client, store, stripe_on):
    stripe_on.fail_sessions = True
    in_cart(client, store["a"])
    response = client.post("/checkout/", follow=True)
    assert b"Payment could not be started" in response.content
    assert Order.objects.get(channel="web").status == "cancelled" and Copy.objects.get(sku=store["a"]).status == "in_stock"


# ---------------------------------------------------------------- the webhook

def test_the_webhook_refuses_a_bad_signature(client, store, stripe_on, deliver):
    order, session, _ = checked_out(client, stripe_on, store["a"])
    event = session_event(session)
    assert deliver(event, sign=False).status_code == 400
    assert deliver(event, secret="whsec_someone_else").status_code == 400
    stale = event | {"id": "evt_stale"}
    import json

    from .fixtures_storefront import signature

    body = json.dumps(stale).encode()
    old = client.post("/webhooks/stripe", data=body, content_type="application/json",
                      HTTP_STRIPE_SIGNATURE=signature(body, WEBHOOK_SECRET, at=int(time.time()) - 3600))
    assert old.status_code == 400
    assert Order.objects.get(id=order.id).status == "open" and not StripeEvent.objects.exists()


def test_a_paid_session_places_and_pays_the_order_once(client, store, stripe_on, deliver, mailoutbox, run_on_commit):
    order, session, _ = checked_out(client, stripe_on, store["a"], store["b"])
    event = session_event(session, shipping=600, tax=212)
    first = run_on_commit(lambda: deliver(event))
    assert first.status_code == 200 and first.json()["outcome"] == "placed"
    order.refresh_from_db()
    assert (order.status, order.payment_status) == ("placed", "paid")
    assert (order.subtotal_cents, order.shipping_cents, order.tax_cents, order.total_cents) == (2500, 600, 212, 3312)
    assert order.email == "reader@example.com" and order.shipping_address["city"] == "Springfield" and order.customer.email == "reader@example.com"
    assert (order.channel_data or {}).get("shipping", {}).get("name") == "Media Mail"
    (payment,) = Payment.objects.filter(order=order)
    assert (payment.method, payment.amount_cents, payment.reference) == ("stripe", 3312, "pi_test_1")
    assert set(Copy.objects.filter(sku__in=[store["a"], store["b"]]).values_list("status", flat=True)) == {"sold"}
    assert run_on_commit(lambda: deliver(event)).json()["outcome"] == "duplicate"
    retry = session_event(session, shipping=600, tax=212)                        # the same payment in a new event
    assert run_on_commit(lambda: deliver(retry)).json()["outcome"] == "already recorded"
    assert Payment.objects.filter(order=order).count() == 1
    (mail,) = mailoutbox
    assert mail.to == ["reader@example.com"] and order.number in mail.subject and "33.12" in mail.body
    assert emails.order_link(order) in mail.body and mail.alternatives[0][1] == "text/html"
    # the success page reads the order; the cart lets go of its books
    html = client.get(f"/checkout/success/?session_id={session['id']}").content.decode()
    assert order.number in html and "your order is placed" in html and "Cart (" not in html


def test_an_expired_session_cancels_the_order_and_puts_the_copies_back(client, store, stripe_on, deliver):
    order, session, _ = checked_out(client, stripe_on, store["a"])
    assert deliver(session_event(session, "checkout.session.expired")).json()["outcome"] == "cancelled"
    assert Order.objects.get(id=order.id).status == "cancelled" and Copy.objects.get(sku=store["a"]).status == "in_stock"
    assert "did not go through" in client.get(f"/checkout/success/?session_id={session['id']}").content.decode()


def test_a_paid_session_for_a_cancelled_order_is_flagged_and_its_payment_kept(client, store, stripe_on, deliver):
    order, session, _ = checked_out(client, stripe_on, store["a"])
    sales.cancel(order.id, reason="hold expired")                                # the hold ran out first
    response = deliver(session_event(session, payment_intent="pi_late"))
    assert response.json()["outcome"] == "flagged"
    order.refresh_from_db()
    assert order.needs_attention and "pi_late" in order.attention_reason and order.status == "cancelled"
    record = StripeEvent.objects.get(type="checkout.session.completed")
    assert (record.order_id, record.reference, record.amount_cents) == (order.id, "pi_late", 1850)


def test_a_paid_order_whose_copy_has_gone_is_flagged_not_placed(client, store, stripe_on, deliver):
    order, session, _ = checked_out(client, stripe_on, store["a"], store["b"])
    sales.remove_line(order.id, order.lines.get(sku=store["b"]).id)             # taken off by hand, then sold at the till
    inventory.sell(store["b"])
    assert deliver(session_event(session)).json()["outcome"] == "flagged"
    order.refresh_from_db()
    assert order.status == "open" and order.needs_attention and store["b"] in order.attention_reason and "31.00" in order.attention_reason
    assert Payment.objects.get(order=order).reference == "pi_test_1"           # the money is on record
    assert StripeEvent.objects.get().amount_cents == 3100
    assert sales.release_expired_holds(timezone.now() + timezone.timedelta(days=1)) == {"released": 0, "flagged": 0}   # never let go by the clock


# ---------------------------------------------------------------- refunds

def placed(client, stripe_on, deliver, *skus):
    order, session, _ = checked_out(client, stripe_on, *skus)
    deliver(session_event(session, payment_intent="pi_refundable"))
    order.refresh_from_db()
    assert order.status == "placed"
    return order


def test_a_staff_refund_of_a_web_order_goes_through_stripe_first(client, store, stripe_on, deliver, as_user, manager):
    order = placed(client, stripe_on, deliver, store["a"])
    line = order.lines.get()
    api = as_user(manager)
    response = api.post(f"/api/v1/orders/{order.id}/refund", {"line_ids": [str(line.id)], "reason": "arrived damaged"}, format="json")
    assert response.status_code == 200, response.json()
    (made,) = stripe_on.refunds
    assert (made["payment_intent"], made["amount"], made["metadata"]["order_number"]) == ("pi_refundable", 1250, order.number)
    refund = Refund.objects.get(order=order)
    assert (refund.method, refund.reference, refund.amount_cents) == ("stripe", made["id"], 1250)
    assert Copy.objects.get(sku=store["a"]).status == "in_stock"
    # Stripe's own event about the same refund changes nothing
    charge = {"id": "evt_charge_1", "type": "charge.refunded", "data": {"object": {
        "id": "ch_1", "payment_intent": "pi_refundable", "amount_refunded": 1250,
        "refunds": {"data": [{"id": made["id"], "amount": 1250, "status": "succeeded"}]}}}}
    assert deliver(charge).json()["outcome"] == "already recorded" and Refund.objects.filter(order=order).count() == 1


def test_when_stripe_refuses_a_refund_nothing_is_refunded(client, store, stripe_on, deliver, as_user, manager):
    order = placed(client, stripe_on, deliver, store["a"])
    stripe_on.fail_refunds = True
    response = as_user(manager).post(f"/api/v1/orders/{order.id}/refund", {"reason": "changed mind"}, format="json")
    assert response.status_code == 409 and "could not be made through stripe" in response.json()["error"]["message"]
    assert not Refund.objects.exists() and Order.objects.get(id=order.id).payment_status == "paid"


def test_a_refund_event_without_its_refunds_asks_stripe_for_them(client, store, stripe_on, deliver, monkeypatch):
    import stripe

    order = placed(client, stripe_on, deliver, store["a"])
    listing = stripe.ListObject.construct_from({"object": "list", "has_more": False, "url": "/v1/refunds", "data": [
        {"id": "re_listed", "object": "refund", "amount": 300, "status": "succeeded"}]}, "sk")
    asked = []
    monkeypatch.setattr(stripe.Refund, "list", lambda **params: asked.append(params) or listing)
    charge = {"id": "evt_charge_3", "type": "charge.refunded", "data": {"object": {"id": "ch_3", "payment_intent": "pi_refundable"}}}
    assert deliver(charge).json()["outcome"] == "recorded 1"
    assert asked[0]["payment_intent"] == "pi_refundable" and Refund.objects.get(order=order).reference == "re_listed"


def test_a_refund_made_on_stripe_is_recorded_and_flagged(client, store, stripe_on, deliver):
    order = placed(client, stripe_on, deliver, store["a"])
    charge = {"id": "evt_charge_2", "type": "charge.refunded", "data": {"object": {
        "id": "ch_2", "payment_intent": "pi_refundable", "amount_refunded": 500,
        "refunds": {"data": [{"id": "re_dashboard", "amount": 500, "status": "succeeded"}]}}}}
    assert deliver(charge).json()["outcome"] == "recorded 1"
    refund = Refund.objects.get(order=order)
    assert (refund.reference, refund.amount_cents) == ("re_dashboard", 500)
    order.refresh_from_db()
    assert order.payment_status == "partially_refunded" and order.needs_attention and "re_dashboard" in order.attention_reason


# ---------------------------------------------------------------- emails after the sale

def test_shipping_a_web_order_emails_the_tracking_number(client, store, stripe_on, deliver, mailoutbox, run_on_commit):
    order = placed(client, stripe_on, deliver, store["a"])
    run_on_commit(lambda: sales.fulfil(order.id, carrier="USPS", service="Media Mail", tracking_number="9400100000000000000000"))
    (mail,) = mailoutbox
    assert "on its way" in mail.subject and "9400100000000000000000" in mail.body and "USPS" in mail.body


def test_the_order_page_opens_by_its_signed_link_only(client, store, stripe_on, deliver):
    order = placed(client, stripe_on, deliver, store["a"])
    token = emails.order_token(order)
    html = client.get(f"/orders/{token}/").content.decode()
    assert order.number in html and "Paid; being packed" in html and "Springfield" in html and "Victory Mansions" not in html
    assert client.get(f"/orders/{token[:-2]}xx/").status_code == 404


def test_a_customer_sees_none_of_the_shops_own_fields(client, store, stripe_on, deliver):
    from bookstore.sales import services as sales_services
    from bookstore.storefront.public import customer_order

    order = placed(client, stripe_on, deliver, store["a"])
    sales_services.flag(order, "internal: check the till drawer")
    order.note = "the owner's note"
    order.save(update_fields=["note"])
    view = customer_order(order)
    flat = repr(view)
    assert not {"note", "attention_reason", "needs_attention", "created_by", "payments", "paid_cents"} & set(view)
    assert "cost_cents" not in flat and "till drawer" not in flat and "owner's note" not in flat
    html = client.get(f"/orders/{emails.order_token(order)}/").content.decode()
    assert "till drawer" not in html and "owner's note" not in html


# ---------------------------------------------------------------- the want list

def test_the_want_list_confirms_by_email_and_tells_once(client, store, mailoutbox, run_on_commit):
    waves = store["waves"]
    assert client.post(f"/books/{waves}/notify/", {"email": "Ada@Example.com"}).status_code == 303
    (confirm,) = mailoutbox
    entry = WantedBook.objects.get()
    assert entry.email == "ada@example.com" and entry.confirmed_at is None and entry.token in confirm.body
    run_on_commit(lambda: inventory.receive(waves, price_cents=800))           # not confirmed: no email yet
    assert len(mailoutbox) == 1
    assert client.get(f"/wants/confirm/{entry.token}/").status_code == 200        # a link scanner's GET changes nothing
    assert WantedBook.objects.get().confirmed_at is None
    assert b"You are on the list" in client.post(f"/wants/confirm/{entry.token}/").content
    for copy in Copy.objects.filter(book_id=waves, status="in_stock"):
        inventory.withdraw(copy.sku, "test")
    run_on_commit(lambda: inventory.receive(waves, price_cents=800))
    run_on_commit(lambda: inventory.receive(waves, price_cents=850))            # a second copy: no second email
    assert len(mailoutbox) == 2 and "The Waves is in stock" in mailoutbox[1].subject and entry.token in mailoutbox[1].body
    assert WantedBook.objects.get().notified_at is not None
    assert client.post(f"/wants/stop/{entry.token}/").status_code == 200 and not WantedBook.objects.exists()


def test_a_signed_in_customer_with_a_verified_address_is_on_the_list_at_once(client, store, mailoutbox, django_user_model):
    from allauth.account.models import EmailAddress

    reader = django_user_model.objects.create_user("reader@example.com", "a long test password")
    EmailAddress.objects.create(user=reader, email=reader.email, verified=True, primary=True)
    client.force_login(reader)
    client.post(f"/books/{store['waves']}/notify/", {"email": reader.email})
    assert WantedBook.objects.get().confirmed_at is not None and mailoutbox == []
    html = client.get("/account/").content.decode()
    assert "The Waves" in html and "waiting for a copy" in html
    assert client.post(f"/books/{store['waves']}/notify/", {"email": "not an address"}, follow=True).status_code == 200
    assert WantedBook.objects.count() == 1
