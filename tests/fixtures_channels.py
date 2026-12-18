"""Fakes of the four sales channels, answering through httpx's MockTransport (and a fake FTP server for
Biblio), so the real request building and response parsing run and no test touches the network. Each fake
keeps what it was sent, for tests to check the shapes."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from django.core.cache import cache
from django.test import override_settings

from bookstore.catalog import services as catalog
from bookstore.conf import current
from bookstore.inventory import services as inventory

SHOP = "the-shop.myshopify.com"
LOCATION = "gid://shopify/Location/77"
SHOPIFY_TOKEN = "shpat_" + "a" * 32
SHOPIFY_SECRET = "shpss_" + "b" * 32
EBAY_TOKEN = "v^1.1#i^1#r^1#p^3#f^0#t^Ul4xMF8z+abc/def=="
VERIFY_TOKEN = "a-verification-token-of-32-chars-at-least"
ENDPOINT = "https://shop.example.com/webhooks/ebay/account-deletion"

CHANNEL_SETTINGS = dict(
    shopify_store_domain=SHOP, shopify_admin_token=SHOPIFY_TOKEN, shopify_webhook_secret=SHOPIFY_SECRET, shopify_location_id=LOCATION,
    ebay_client_id="client-id", ebay_client_secret="client-secret", ebay_refresh_token="refresh-token", ebay_fulfillment_policy_id="fp1",
    ebay_payment_policy_id="pp1", ebay_return_policy_id="rp1", ebay_merchant_location_key="shop", ebay_verification_token=VERIFY_TOKEN,
    ebay_notification_endpoint=ENDPOINT, abebooks_username="seller", abebooks_api_key="abe-key", biblio_user="biblio-user",
    biblio_password="biblio-pass",
)


class FakeShopify:
    def __init__(self) -> None:
        self.products: dict[str, dict[str, Any]] = {}      # handle -> product
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fulfillment_orders: dict[str, list[dict[str, Any]]] = {}   # order gid -> fulfillment orders
        self.fulfillments: list[dict[str, Any]] = []
        self.throttle = 0

    def product(self, handle: str, sku: str, *, status: str = "ACTIVE") -> dict[str, Any]:
        n = len(self.products) + 1
        self.products[handle] = {"id": f"gid://shopify/Product/{n}", "handle": handle, "status": status, "sku": sku, "quantity": 1,
                                 "inventory_item_id": f"gid://shopify/InventoryItem/{n}", "input": {}}
        return self.products[handle]

    def ops(self, name: str) -> list[dict[str, Any]]:
        return [v for op, v in self.calls if op == name]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/admin/oauth/access_token":
            return httpx.Response(200, json={"access_token": "shpat_from_client_credentials", "expires_in": 86399})
        assert request.url.path == "/admin/api/2026-10/graphql.json", request.url.path
        assert request.headers["X-Shopify-Access-Token"] == SHOPIFY_TOKEN
        body = json.loads(request.content)
        query, v = body["query"], body["variables"]
        if self.throttle:
            self.throttle -= 1
            return httpx.Response(200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
                                             "extensions": {"cost": {"requestedQueryCost": 10, "throttleStatus": {"currentlyAvailable": 0, "restoreRate": 100}}}})
        if "productSet(" in query:
            self.calls.append(("productSet", v))
            data = v["input"]
            handle = v["identifier"]["handle"]
            product = self.products.get(handle) or self.product(handle, data["variants"][0]["sku"])
            product.update(status=data["status"], sku=data["variants"][0]["sku"], input=data,
                           quantity=data["variants"][0]["inventoryQuantities"][0]["quantity"])
            return httpx.Response(200, json={"data": {"productSet": {"userErrors": [], "product": {
                "id": product["id"], "handle": handle, "status": product["status"], "onlineStoreUrl": f"https://{SHOP}/products/{handle}",
                "variants": {"nodes": [{"id": product["id"].replace("Product", "ProductVariant"), "sku": product["sku"],
                                        "inventoryItem": {"id": product["inventory_item_id"]}}]}}}}})
        if "productUpdate(" in query:
            self.calls.append(("productUpdate", v))
            found = [p for p in self.products.values() if p["id"] == v["product"]["id"]]
            if not found:
                return httpx.Response(200, json={"data": {"productUpdate": {"product": None, "userErrors": [{"field": ["id"], "message": "Product does not exist"}]}}})
            found[0]["status"] = v["product"]["status"]
            return httpx.Response(200, json={"data": {"productUpdate": {"product": {"id": found[0]["id"], "status": found[0]["status"]}, "userErrors": []}}})
        if "inventorySetQuantities(" in query:
            assert "@idempotent(key: $key)" in query and v["key"]
            q = v["input"]["quantities"][0]
            assert "changeFromQuantity" in q and q["locationId"] == LOCATION
            self.calls.append(("inventorySetQuantities", v))
            for p in self.products.values():
                if p["inventory_item_id"] == q["inventoryItemId"]:
                    p["quantity"] = q["quantity"]
            return httpx.Response(200, json={"data": {"inventorySetQuantities": {"inventoryAdjustmentGroup": {"reason": "correction"}, "userErrors": []}}})
        if "publishablePublish(" in query:
            self.calls.append(("publishablePublish", v))
            return httpx.Response(200, json={"data": {"publishablePublish": {"userErrors": []}}})
        if "query FindCopy" in query:
            handle = v["query"].removeprefix("handle:")
            p = self.products.get(handle)
            nodes = [{"id": p["id"], "handle": handle, "variants": {"nodes": [{"inventoryItem": {"id": p["inventory_item_id"]}}]}}] if p else []
            return httpx.Response(200, json={"data": {"products": {"nodes": nodes}}})
        if "query LiveCopies" in query:
            assert "status:active" in v["query"] and "1984-bookstore" in v["query"]
            nodes = [{"id": p["id"], "handle": p["handle"], "variants": {"nodes": [{"sku": p["sku"]}]}} for p in self.products.values()
                     if p["status"] == "ACTIVE"]
            return httpx.Response(200, json={"data": {"products": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}})
        if "query OpenFulfillmentOrders" in query:
            return httpx.Response(200, json={"data": {"order": {"id": v["id"], "fulfillmentOrders": {"nodes": self.fulfillment_orders.get(v["id"], [])}}}})
        if "fulfillmentCreate(" in query:
            self.fulfillments.append(v["fulfillment"])
            return httpx.Response(200, json={"data": {"fulfillmentCreate": {"fulfillment": {"id": "gid://shopify/Fulfillment/1", "status": "SUCCESS"},
                                                                            "userErrors": []}}})
        raise AssertionError(f"unexpected Shopify query: {query[:80]}")


class FakeEbay:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.offers: dict[str, dict[str, Any]] = {}
        self.orders: list[dict[str, Any]] = []
        self.shipments: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[tuple[str, str]] = []
        self.tokens = 0
        self.fail: dict[str, list[int]] = {}   # "POST withdraw" -> statuses to answer first

    def _failing(self, key: str) -> httpx.Response | None:
        queue = self.fail.get(key)
        if queue:
            return httpx.Response(queue.pop(0), json={"errors": [{"errorId": 25001, "message": "A system error has occurred"}]})
        return None

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.requests.append((method, path))
        if path == "/identity/v1/oauth2/token":
            self.tokens += 1
            form = parse_qs(request.content.decode())
            assert request.headers["Authorization"] == "Basic " + base64.b64encode(b"client-id:client-secret").decode()
            assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["refresh-token"]
            assert "sell.inventory" in form["scope"][0] and "sell.fulfillment" in form["scope"][0]
            return httpx.Response(200, json={"access_token": EBAY_TOKEN, "expires_in": 7200, "token_type": "User Access Token"})
        assert request.headers["Authorization"] == f"Bearer {EBAY_TOKEN}"
        if path.startswith("/sell/inventory/"):
            assert request.headers["Content-Language"] == "en-US"
        if path.startswith("/sell/inventory/v1/inventory_item/") and method == "PUT":
            sku = path.rsplit("/", 1)[1]
            self.items[sku] = json.loads(request.content)
            return httpx.Response(204)
        if path == "/sell/inventory/v1/inventory_item" and method == "GET":
            items = [{"sku": sku, "availability": item["availability"]} for sku, item in self.items.items()]
            return httpx.Response(200, json={"inventoryItems": items, "total": len(items)})
        if path == "/sell/inventory/v1/bulk_update_price_quantity":
            responses = []
            for r in json.loads(request.content)["requests"]:
                if r["sku"] in self.items:
                    self.items[r["sku"]]["availability"]["shipToLocationAvailability"]["quantity"] = r["shipToLocationAvailability"]["quantity"]
                responses.append({"sku": r["sku"], "statusCode": 200})
            return httpx.Response(200, json={"responses": responses})
        if path == "/sell/inventory/v1/offer" and method == "GET":
            offers = [o for o in self.offers.values() if o["sku"] == request.url.params["sku"]]
            return httpx.Response(200, json={"offers": offers, "total": len(offers)}) if offers else \
                httpx.Response(404, json={"errors": [{"errorId": 25713, "message": "This Offer is not available"}]})
        if path == "/sell/inventory/v1/offer" and method == "POST":
            body = json.loads(request.content)
            offer_id = str(1000 + len(self.offers))
            self.offers[offer_id] = {**body, "offerId": offer_id, "status": "UNPUBLISHED"}
            return httpx.Response(201, json={"offerId": offer_id})
        if path.startswith("/sell/inventory/v1/offer/"):
            parts = path.split("/")
            offer_id, action = parts[5], (parts[6] if len(parts) > 6 else None)
            offer = self.offers[offer_id]
            if action is None and method == "PUT":
                offer.update(json.loads(request.content))
                return httpx.Response(204)
            if action == "publish":
                offer["status"] = "PUBLISHED"
                offer["listing"] = {"listingId": f"11{offer_id}", "listingStatus": "ACTIVE"}
                return httpx.Response(200, json={"listingId": offer["listing"]["listingId"]})
            if action == "withdraw":
                failing = self._failing("POST withdraw")
                if failing:
                    return failing
                if offer["status"] != "PUBLISHED":
                    return httpx.Response(400, json={"errors": [{"errorId": 25713, "message": "This Offer is not available : ended."}]})
                offer["status"] = "UNPUBLISHED"
                return httpx.Response(200, json={"listingId": offer.pop("listing")["listingId"]})
        if path == "/sell/fulfillment/v1/order" and method == "GET":
            assert request.url.params["filter"].startswith("lastmodifieddate:[") and request.url.params["filter"].endswith("..]")
            return httpx.Response(200, json={"orders": self.orders, "total": len(self.orders), "limit": 200, "offset": 0})
        if path.endswith("/shipping_fulfillment") and method == "POST":
            body = json.loads(request.content)
            self.shipments.append((path.split("/")[5], body))
            return httpx.Response(201, headers={"Location": f"https://api.ebay.com{path}/{body.get('trackingNumber', '999')}"})
        raise AssertionError(f"unexpected eBay call: {method} {path}")


class FakeAbeBooks:
    def __init__(self) -> None:
        self.books: dict[str, dict[str, Any]] = {}
        self.sent: list[bytes] = []
        self.orders: list[str] = []          # purchaseOrder XML fragments answered by getAllNewOrders
        self.updates: list[ET.Element] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request.content)
        assert request.content.startswith(b"<?xml version='1.0' encoding='ISO-8859-1'?>")
        root = ET.fromstring(request.content)
        assert root.findtext("action/username") == "seller" and root.findtext("action/password") == "abe-key"
        if request.url.port == 10027:
            assert root.tag == "inventoryUpdateRequest" and root.find("action").get("name") == "bookupdate"
            answers = []
            for book in root.iter("Abebook"):
                sku, kind = book.findtext("vendorBookID"), book.findtext("transactionType")
                if kind == "add":
                    self.books[sku] = {child.tag: (child.text, dict(child.attrib)) for child in book}
                    code, message = "600", "Book added or updated"
                elif sku in self.books:
                    del self.books[sku]
                    code, message = "600", "Book deleted"
                else:
                    code, message = "601", "Book id is not valid"
                answers.append(f"<Abebook><code>{code}</code><message>{message}</message><transactionType>{kind.upper()}</transactionType>"
                               f"<vendorBookID>{sku}</vendorBookID></Abebook>")
            return httpx.Response(200, content=f"<inventoryUpdateResponse version=\"1.0\"><code>600</code><AbebookList>{''.join(answers)}"
                                               f"</AbebookList></inventoryUpdateResponse>".encode())
        assert request.url.port == 10003 and root.tag == "orderUpdateRequest"
        action = root.find("action").get("name")
        if action == "getAllNewOrders":
            return httpx.Response(200, content=f"<orderUpdateResponse version=\"1.3\"><purchaseOrderList>{''.join(self.orders)}"
                                               f"</purchaseOrderList></orderUpdateResponse>".encode())
        if action == "update":                 # an order whose status changed is no longer new
            self.updates.append(root)
            order_id = root.find("purchaseOrder").get("id")
            self.orders = [o for o in self.orders if f'<purchaseOrder id="{order_id}">' not in o]
            return httpx.Response(200, content=b"<orderUpdateResponse version=\"1.3\"><code>600</code></orderUpdateResponse>")
        raise AssertionError(f"unexpected AbeBooks action {action}")


class FakeChannels:
    def __init__(self) -> None:
        self.shopify, self.ebay, self.abebooks = FakeShopify(), FakeEbay(), FakeAbeBooks()
        self.uploads: list[tuple[str, str]] = []   # (file name, content) sent to Biblio

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == SHOP:
            return self.shopify.handle(request)
        if host == "api.ebay.com":
            return self.ebay.handle(request)
        if host in ("inventoryupdate.abebooks.com", "orderupdate.abebooks.com"):
            return self.abebooks.handle(request)
        raise AssertionError(f"a request to {request.url} reached the fake network")

    def ftp(self, *args: Any, **kwargs: Any) -> "FakeFTP":
        return FakeFTP(self)

    @property
    def last_file(self) -> str:
        return self.uploads[-1][1]


class FakeFTP:
    def __init__(self, owner: FakeChannels) -> None:
        self.owner, self.secured, self.logged_in = owner, False, False

    def connect(self, host: str, port: int) -> None:
        assert host == "ftp.biblio.com" and port == 21

    def login(self, user: str, password: str) -> None:
        assert (user, password) == ("biblio-user", "biblio-pass")
        self.logged_in = True

    def prot_p(self) -> None:
        self.secured = True

    def set_pasv(self, value: bool) -> None:
        assert value

    def storbinary(self, command: str, data: io.BytesIO) -> None:
        assert self.logged_in and self.secured and command.startswith("STOR ")
        self.owner.uploads.append((command.removeprefix("STOR "), data.read().decode("utf-8")))

    def quit(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def channels(monkeypatch):
    """Every channel on, each answered by its fake. Celery runs tasks in-process here; on-commit hooks run
    only inside ``django_capture_on_commit_callbacks(execute=True)``."""
    from bookstore.channels import biblio, http

    fake = FakeChannels()
    monkeypatch.setattr(http, "TRANSPORT", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(http, "sleep", lambda seconds: None)
    monkeypatch.setattr(biblio, "FTP_CLASSES", {"ftps": FakeFTP_TLS(fake), "ftp": fake.ftp})
    cache.clear()
    with override_settings(SHOP=current().override(**CHANNEL_SETTINGS)):
        yield fake
    cache.clear()


class FakeFTP_TLS:
    """Stands in for ``ftplib.FTP_TLS`` (``isinstance`` checks in biblio.upload see the subclass)."""

    def __init__(self, owner: FakeChannels) -> None:
        self.owner = owner

    def __call__(self, *args: Any, **kwargs: Any):
        import ftplib

        owner = self.owner

        class TLS(FakeFTP, ftplib.FTP_TLS):
            def __init__(self) -> None:
                FakeFTP.__init__(self, owner)

        return TLS()


@pytest.fixture
def stock():
    """Three copies of catalogued books, priced, and one that may not be listed (no price)."""
    orwell = catalog.add_book(title="Nineteen Eighty-Four", authors=["George Orwell"], isbn="9780451524935", publisher="Signet Classic",
                              published_year=1961, binding="paperback", language="eng", cover_url="https://covers.openlibrary.org/b/id/1-L.jpg",
                              subjects=["Dystopias"])
    woolf = catalog.add_book(title="The Waves", authors=["Virginia Woolf"], publisher="Hogarth Press", published_year=1931, binding="hardcover")
    (a,) = inventory.receive(orwell, price_cents=1250, condition="very_good", condition_notes="Light wear; name on endpaper")
    (b,) = inventory.receive(woolf, price_cents=4500, condition="good", jacket_condition="fair", first_edition=True, weight_grams=480)
    (c,) = inventory.receive(orwell, price_cents=900)
    (d,) = inventory.receive(woolf)
    return {"a": a, "b": b, "c": c, "unpriced": d}


def shopify_signature(body: bytes, secret: str = SHOPIFY_SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def shopify_order(order_id: int, skus_prices: list[tuple[str, str]], *, shipping: str = "4.00", tax: str = "0.83", discount: str = "0.00",
                  financial_status: str = "paid") -> dict[str, Any]:
    from decimal import Decimal

    subtotal = sum(Decimal(p) for _, p in skus_prices)
    total = subtotal - Decimal(discount) + Decimal(shipping) + Decimal(tax)
    return {"id": order_id, "admin_graphql_api_id": f"gid://shopify/Order/{order_id}", "name": f"#{order_id % 10000}", "email": "reader@example.com",
            "currency": "USD", "financial_status": financial_status, "test": False, "created_at": "2026-12-15T10:00:00-05:00",
            "processed_at": "2026-12-15T10:00:01-05:00", "total_price": f"{total:.2f}", "subtotal_price": f"{subtotal - Decimal(discount):.2f}",
            "total_tax": tax, "total_discounts": discount, "taxes_included": False,
            "total_shipping_price_set": {"shop_money": {"amount": shipping, "currency_code": "USD"}},
            "line_items": [{"id": 9000 + i, "sku": sku, "price": price, "quantity": 1, "title": "A book"} for i, (sku, price) in enumerate(skus_prices)],
            "shipping_address": {"first_name": "Winston", "last_name": "Smith", "name": "Winston Smith", "address1": "Victory Mansions",
                                 "address2": "Flat 7", "city": "London", "province_code": "", "zip": "EC1", "country_code": "GB", "phone": "555"},
            "customer": {"id": 1, "email": "reader@example.com", "first_name": "Winston", "last_name": "Smith"}}


def ebay_order(order_id: str, sku: str, price: str = "12.50", *, shipping: str = "4.00", paid: str = "PAID", cancelled: bool = False) -> dict[str, Any]:
    return {"orderId": order_id, "creationDate": "2026-12-14T21:05:11.000Z", "lastModifiedDate": "2026-12-14T21:06:40.000Z",
            "orderFulfillmentStatus": "NOT_STARTED", "orderPaymentStatus": paid,
            "cancelStatus": {"cancelState": "CANCELED" if cancelled else "NONE_REQUESTED", "cancelRequests": []},
            "buyer": {"username": "buyer123", "buyerRegistrationAddress": {"fullName": "A. Buyer", "email": "buyer@example.com"}},
            "pricingSummary": {"priceSubtotal": {"value": price, "currency": "USD"}, "deliveryCost": {"value": shipping, "currency": "USD"},
                               "total": {"value": "16.50", "currency": "USD"}},
            "fulfillmentStartInstructions": [{"shippingStep": {"shipTo": {"fullName": "A. Buyer", "contactAddress": {
                "addressLine1": "1 Main St", "city": "Portland", "stateOrProvince": "OR", "postalCode": "97201", "countryCode": "US"},
                "primaryPhone": {"phoneNumber": "555"}, "email": "buyer@example.com"}}}],
            "lineItems": [{"lineItemId": "10012345678901", "legacyItemId": "1", "sku": sku, "title": "A book", "quantity": 1,
                           "lineItemCost": {"value": price, "currency": "USD"},
                           "ebayCollectAndRemitTaxes": [{"taxType": "STATE_SALES_TAX", "amount": {"value": "1.10", "currency": "USD"}}]}],
            "paymentSummary": {"payments": [{"paymentStatus": "PAID", "paymentDate": "2026-12-14T21:05:30.000Z",
                                             "amount": {"value": "17.60", "currency": "USD"}}]}}


def abebooks_order(order_id: str, items: list[tuple[str, str, str]], *, method: str = "CC", shipping: str = "4.00") -> str:
    """A purchaseOrder as getAllNewOrders answers it: items are (item id, SKU, price)."""
    from decimal import Decimal

    subtotal = sum(Decimal(p) for _, _, p in items)
    rows = "".join(f"<purchaseOrderItem id=\"{i}\"><book id=\"b{i}\"><title>A book</title><vendorKey>{sku}</vendorKey>"
                   f"<price currency=\"USD\">{price}</price></book><status code=\"05\">Ordered</status></purchaseOrderItem>"
                   for i, sku, price in items)
    return (f"<purchaseOrder id=\"{order_id}\"><buyer id=\"7\"><email>abe@example.com</email><mailingAddress><city>Leeds</city><code>LS1</code>"
            f"<country>GB</country><name>Julia</name><phone>555</phone><region></region><street>1 Lane</street><street2/></mailingAddress></buyer>"
            f"<orderDate><date><day>14</day><month>12</month><year>2026</year></date><time><hour>9</hour><minute>5</minute><second>0</second></time></orderDate>"
            f"<orderTotals><shipping currency=\"USD\">{shipping}</shipping><subtotal currency=\"USD\">{subtotal}</subtotal><tax currency=\"USD\">0.00</tax>"
            f"<total currency=\"USD\">{subtotal + Decimal(shipping)}</total></orderTotals><purchaseMethod>{method}</purchaseMethod>"
            f"<purchaseOrderItemList>{rows}</purchaseOrderItemList><status>Ordered</status></purchaseOrder>")
