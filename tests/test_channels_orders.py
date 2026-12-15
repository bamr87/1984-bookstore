"""Sales channels, orders: Shopify's webhooks (signed, stored once, imported once), an order for a copy that
had already gone (made with what could be taken, and flagged naming the SKU), cancellations and refunds from a
channel, eBay and AbeBooks polled, eBay's account-deletion endpoint, Biblio's orders entered by hand, and a
shipment's tracking sent back to the channel the order came from."""

import hashlib
import json

import pytest
from django.core.management import call_command
from django.test import Client, override_settings

from bookstore.channels import services, shopify
from bookstore.channels.models import ChannelSync, Listing, WebhookEvent
from bookstore.conf import current
from bookstore.inventory.models import Copy
from bookstore.sales import services as sales
from bookstore.sales.models import Order, Shipment

pytest_plugins = ["tests.fixtures_channels"]   # the channels and stock fixtures

pytest.register_assert_rewrite("tests.fixtures_channels")   # its fakes' asserts report like a test's
from tests.fixtures_channels import ENDPOINT, VERIFY_TOKEN, abebooks_order, ebay_order, shopify_order, shopify_signature  # noqa: E402 - after the rewrite is registered


def deliver(payload: dict, *, topic: str = "orders/create", webhook_id: str = "wh-1", signature: str | None = None):
    body = json.dumps(payload).encode()
    return Client().post("/webhooks/shopify", body, content_type="application/json",
                         HTTP_X_SHOPIFY_HMAC_SHA256=signature if signature is not None else shopify_signature(body),
                         HTTP_X_SHOPIFY_TOPIC=topic, HTTP_X_SHOPIFY_WEBHOOK_ID=webhook_id,
                         HTTP_X_SHOPIFY_SHOP_DOMAIN="the-shop.myshopify.com")


# -- Shopify ---------------------------------------------------------------------------------------
def test_a_shopify_webhook_with_a_bad_signature_is_refused(channels, stock):
    payload = shopify_order(5001, [(stock["a"]["sku"], "12.50")])
    refused = deliver(payload, signature="bm90IHRoZSBzaWduYXR1cmU=")
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "auth.invalid_signature"
    assert deliver(payload, signature="").status_code == 401
    assert not WebhookEvent.objects.exists() and not Order.objects.exists()
    with override_settings(SHOP=current().override(shopify_webhook_secret=None)):
        assert deliver(payload).status_code == 503


def test_a_shopify_order_is_imported_once_even_when_delivered_twice(channels, stock, django_capture_on_commit_callbacks):
    sku = stock["a"]["sku"]
    services.sync_copy(stock["a"]["id"], ["shopify", "ebay"])
    payload = shopify_order(5002, [(sku, "12.50")], shipping="4.00", tax="0.83")
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            assert deliver(payload, webhook_id="wh-5002").status_code == 200
    assert WebhookEvent.objects.get().processed_at is not None
    order = Order.objects.get()
    assert order.number.startswith("SH-") and order.external_id == "5002" and order.status == "placed" and order.payment_status == "paid"
    assert (order.subtotal_cents, order.shipping_cents, order.tax_cents, order.total_cents) == (1250, 400, 83, 1733)
    payment = order.payments.get()
    assert payment.method == "shopify" and payment.reference == "5002" and payment.amount_cents == 1733
    assert order.shipping_address["city"] == "London" and order.name == "Winston Smith" and not order.needs_attention
    assert Copy.objects.get(sku=sku).status == "sold"
    shopify_listing, ebay_listing = Listing.objects.get(copy__sku=sku, channel="shopify"), Listing.objects.get(copy__sku=sku, channel="ebay")
    assert shopify_listing.status == "ended" and shopify_listing.detail["ended"] == "sold on shopify"
    assert not channels.shopify.ops("productUpdate")                       # Shopify sold it: nothing to call there
    assert ebay_listing.status == "ended" and channels.ebay.offers[ebay_listing.external_id]["status"] == "UNPUBLISHED"
    assert services.import_order(shopify.parse_order(payload)) == (order, False)
    assert Order.objects.count() == 1


def test_an_order_for_a_copy_already_sold_elsewhere_is_made_and_flagged(channels, stock, django_capture_on_commit_callbacks):
    gone, still = stock["a"]["sku"], stock["b"]["sku"]
    sales.quick_sale(gone)                                                  # sold at the till first
    with django_capture_on_commit_callbacks(execute=True):
        deliver(shopify_order(5003, [(gone, "12.50"), (still, "45.00")], shipping="4.00", tax="0.00"), webhook_id="wh-5003")
    order = Order.objects.get(external_id="5003")
    assert order.needs_attention and f"{gone} had already gone" in order.attention_reason and "Cancel what could not be taken on Shopify" in order.attention_reason
    assert [line.sku for line in order.lines.all()] == [still] and order.status == "placed"
    assert order.total_cents == 4900 and order.payments.get().amount_cents == 4900      # what can be kept; the rest is refunded there
    with django_capture_on_commit_callbacks(execute=True):
        deliver(shopify_order(5004, [(gone, "12.50")]), webhook_id="wh-5004")
    nothing = Order.objects.get(external_id="5004")
    assert nothing.status == "cancelled" and nothing.needs_attention and "nothing on it could be taken" in nothing.attention_reason
    assert not nothing.payments.exists()


def test_a_test_order_from_shopify_sells_nothing(channels, stock, django_capture_on_commit_callbacks):
    payload = dict(shopify_order(5005, [(stock["a"]["sku"], "12.50")]), test=True)
    with django_capture_on_commit_callbacks(execute=True):
        deliver(payload, webhook_id="wh-5005")
    assert not Order.objects.exists() and WebhookEvent.objects.get().processed_at and Copy.objects.get(sku=stock["a"]["sku"]).status == "in_stock"


def test_shopify_refunds_and_cancellations_come_back_here(channels, stock, django_capture_on_commit_callbacks):
    a, b = stock["a"]["sku"], stock["b"]["sku"]
    with django_capture_on_commit_callbacks(execute=True):
        deliver(shopify_order(5006, [(a, "12.50"), (b, "45.00")], shipping="0.00", tax="0.00"), webhook_id="wh-5006")
    order = Order.objects.get(external_id="5006")
    refund = {"id": 7001, "order_id": 5006, "refund_line_items": [{"line_item_id": 9001, "quantity": 1, "restock_type": "return",
                                                                   "subtotal": 45.0, "line_item": {"sku": b}}],
              "transactions": [{"amount": "45.00", "kind": "refund", "status": "success"}, {"amount": "1.00", "kind": "refund", "status": "failure"}]}
    for webhook_id in ("wh-r1", "wh-r1", "wh-r2"):                         # the same refund, delivered under two ids
        with django_capture_on_commit_callbacks(execute=True):
            deliver(refund, topic="refunds/create", webhook_id=webhook_id)
    order.refresh_from_db()
    assert order.refunds.count() == 1 and order.refunds.get().amount_cents == 4500 and order.payment_status == "partially_refunded"
    assert Copy.objects.get(sku=b).status == "in_stock" and Listing.objects.get(copy__sku=b, channel="ebay").status == "active"   # listed again
    with django_capture_on_commit_callbacks(execute=True):
        deliver({"id": 5006, "cancel_reason": "customer"}, topic="orders/cancelled", webhook_id="wh-c1")
    order.refresh_from_db()
    assert order.status == "cancelled" and order.payment_status == "refunded" and Copy.objects.get(sku=a).status == "in_stock"


# -- eBay ------------------------------------------------------------------------------------------
def test_ebay_orders_are_polled_and_imported_once(channels, stock, django_capture_on_commit_callbacks):
    sku = stock["a"]["sku"]
    services.sync_copy(stock["a"]["id"], ["ebay", "abebooks"])
    channels.ebay.orders = [ebay_order("12-34567-89012", sku), ebay_order("12-00000-00001", stock["b"]["sku"], paid="PENDING")]
    with django_capture_on_commit_callbacks(execute=True):
        first = services.poll_orders("ebay")
    second = services.poll_orders("ebay")
    assert first == {"seen": 2, "imported": 1, "unpaid": 1, "flagged": 0} and second["known"] == 1 and Order.objects.count() == 1
    order = Order.objects.get()
    assert order.number.startswith("E-") and order.tax_cents == 0 and order.total_cents == 1650 and order.payment_status == "paid"
    assert order.payments.get().reference == "12-34567-89012" and order.shipping_address["postal_code"] == "97201"
    assert "buyer123" not in json.dumps(order.channel_data)                 # no eBay user name is kept
    assert sku not in channels.abebooks.books and Listing.objects.get(copy__sku=sku, channel="ebay").detail["ended"] == "sold on ebay"
    assert ChannelSync.objects.filter(channel="ebay", kind="orders").count() == 2
    channels.ebay.orders = [ebay_order("12-34567-89012", sku, cancelled=True)]
    with django_capture_on_commit_callbacks(execute=True):
        assert services.poll_orders("ebay")["cancelled"] == 1
    order.refresh_from_db()
    assert order.status == "cancelled" and order.payment_status == "refunded" and Copy.objects.get(sku=sku).status == "in_stock"


def test_ebays_account_deletion_endpoint(channels):
    client = Client()
    answer = client.get("/webhooks/ebay/account-deletion", {"challenge_code": "abc123"})
    assert answer.status_code == 200 and answer["Content-Type"] == "application/json"
    assert answer.json() == {"challengeResponse": hashlib.sha256(("abc123" + VERIFY_TOKEN + ENDPOINT).encode()).hexdigest()}
    assert client.get("/webhooks/ebay/account-deletion").status_code == 400
    note = {"metadata": {"topic": "MARKETPLACE_ACCOUNT_DELETION", "schemaVersion": "1.0"},
            "notification": {"notificationId": "n-1", "eventDate": "2026-12-15T00:00:00.000Z", "publishAttemptCount": 1,
                             "data": {"username": "buyer123", "userId": "ma8vp1jySJC", "eiasToken": "nY+sHZ2PrBmdj6wVnY+sEZ2PrA2dj6w"}}}
    for _ in range(2):
        assert client.post("/webhooks/ebay/account-deletion", json.dumps(note), content_type="application/json").status_code == 204
    event = WebhookEvent.objects.get(provider="ebay")
    assert event.processed_at and "buyer123" not in json.dumps(event.payload) and "ma8vp1jySJC" not in json.dumps(event.payload)
    with override_settings(SHOP=current().override(ebay_verification_token=None)):
        assert client.get("/webhooks/ebay/account-deletion", {"challenge_code": "x"}).status_code == 503


# -- AbeBooks and Biblio ---------------------------------------------------------------------------
def test_abebooks_orders_are_polled_and_seller_direct_ones_accepted(channels, stock, django_capture_on_commit_callbacks):
    a, b = stock["a"]["sku"], stock["b"]["sku"]
    channels.abebooks.orders = [abebooks_order("AB-1", [("11", a, "12.50")]), abebooks_order("AB-2", [("21", b, "45.00")], method="SD")]
    with django_capture_on_commit_callbacks(execute=True):
        first = services.poll_orders("abebooks")
    assert first == {"seen": 2, "imported": 2, "flagged": 0, "accepted": 1}
    assert services.poll_orders("abebooks") == {"seen": 1, "known": 1, "flagged": 0}     # the accepted one is no longer new there
    card, direct = Order.objects.get(external_id="AB-1"), Order.objects.get(external_id="AB-2")
    assert card.number.startswith("A-") and card.payment_status == "paid" and card.total_cents == 1650 and card.shipping_address["city"] == "Leeds"
    assert direct.payment_status == "unpaid" and direct.status == "placed"
    (accepted,) = channels.abebooks.updates
    assert accepted.find("purchaseOrder").get("id") == "AB-2" and accepted.findtext(".//purchaseOrderItem[@id='21']/status") == "availabilityConfirmed"


def test_biblio_orders_are_entered_by_hand(api, as_user, manager, channels, stock, django_capture_on_commit_callbacks, capsys):
    body = {"order_id": "1005-8000000-3000000", "lines": [{"sku": stock["b"]["sku"]}], "shipping": "4.00", "name": "Julia",
            "email": "julia@example.com", "address": {"line1": "1 Lane", "city": "Leeds", "country": "GB"}}
    assert api.post("/api/v1/channels/biblio/orders", body, format="json").status_code == 403
    boss = as_user(manager)
    with django_capture_on_commit_callbacks(execute=True):
        made = boss.post("/api/v1/channels/biblio/orders", body, format="json")
    assert made.status_code == 201
    order = made.json()
    assert order["number"].startswith("B-") and order["total_cents"] == 4900 and order["payments"][0]["method"] == "biblio"
    assert order["shipping_address"]["city"] == "Leeds" and order["status"] == "placed"
    again = boss.post("/api/v1/channels/biblio/orders", body, format="json")
    assert again.status_code == 200 and again.json()["id"] == order["id"]
    call_command("channels", "import-order", "biblio", "--order-id", "1005-1", "--sku", f"{stock['a']['sku']}=10.00", "--shipping", "3.50")
    out = capsys.readouterr().out
    assert "entered, placed, total 13.50" in out and Order.objects.get(external_id="1005-1").payments.get().amount_cents == 1350


# -- fulfilment going out --------------------------------------------------------------------------
def test_a_shipment_sends_its_tracking_to_the_channel(channels, stock, django_capture_on_commit_callbacks):
    a, b = stock["a"]["sku"], stock["b"]["sku"]
    with django_capture_on_commit_callbacks(execute=True):
        deliver(shopify_order(5010, [(a, "12.50")]), webhook_id="wh-5010")
    shop_order = Order.objects.get(external_id="5010")
    channels.shopify.fulfillment_orders["gid://shopify/Order/5010"] = [
        {"id": "gid://shopify/FulfillmentOrder/1", "status": "OPEN", "supportedActions": [{"action": "CREATE_FULFILLMENT"}],
         "lineItems": {"nodes": [{"id": "gid://shopify/FulfillmentOrderLineItem/1", "remainingQuantity": 1, "lineItem": {"sku": a}},
                                 {"id": "gid://shopify/FulfillmentOrderLineItem/2", "remainingQuantity": 1, "lineItem": {"sku": "NOT-OURS"}}]}}]
    with django_capture_on_commit_callbacks(execute=True):
        sales.fulfil(shop_order.id, carrier="USPS", tracking_number="9400 1000 0000")
    (sent,) = channels.shopify.fulfillments
    assert sent["trackingInfo"] == {"company": "USPS", "number": "9400 1000 0000"} and sent["notifyCustomer"] is True
    assert sent["lineItemsByFulfillmentOrder"] == [{"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/1",
                                                    "fulfillmentOrderLineItems": [{"id": "gid://shopify/FulfillmentOrderLineItem/1", "quantity": 1}]}]
    assert services.push_fulfilment(shop_order.shipments.get().id) == "sent already" and len(channels.shopify.fulfillments) == 1

    channels.ebay.orders = [ebay_order("12-1", b, price="45.00")]
    with django_capture_on_commit_callbacks(execute=True):
        services.poll_orders("ebay")
        sales.fulfil(Order.objects.get(external_id="12-1").id, carrier="ups", tracking_number="1Z-999 AA1")
    ((order_id, body),) = channels.ebay.shipments
    assert order_id == "12-1" and body["lineItems"] == [{"lineItemId": "10012345678901", "quantity": 1}]
    assert body["shippingCarrierCode"] == "UPS" and body["trackingNumber"] == "1Z999AA1" and body["shippedDate"].endswith(".000Z")


def test_a_refused_fulfilment_flags_the_order(channels, stock, django_capture_on_commit_callbacks):
    channels.abebooks.orders = [abebooks_order("AB-9", [("91", stock["a"]["sku"], "12.50")])]
    with django_capture_on_commit_callbacks(execute=True):
        services.poll_orders("abebooks")
    order = Order.objects.get(external_id="AB-9")
    with django_capture_on_commit_callbacks(execute=True):
        sales.fulfil(order.id, carrier="Royal Mail", tracking_number="RM123GB")
    update = channels.abebooks.updates[-1]
    assert update.findtext(".//shipping/trackingCode") == "RM123GB" and update.findtext(".//purchaseOrderItem[@id='91']/status") == "Shipped"
    order.refresh_from_db()
    assert not order.needs_attention
    shipment = Shipment.objects.create(order=order, carrier="Royal Mail")       # a second parcel
    Order.objects.filter(id=order.id).update(channel_data={})               # the AbeBooks item ids lost
    assert services.push_fulfilment(shipment.id) == "refused"
    order.refresh_from_db()
    assert order.needs_attention and "could not tell AbeBooks it shipped" in order.attention_reason
