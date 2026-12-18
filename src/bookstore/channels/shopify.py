"""Shopify, through the Admin GraphQL API (``BOOKSTORE_SHOPIFY_API_VERSION``, 2026-10 by default).

One product per copy: its handle is the SKU, its one variant carries the SKU, the price and a quantity of 1
at ``BOOKSTORE_SHOPIFY_LOCATION_ID``. ``productSet`` upserts it by handle, so a retry never makes a second
product. Ending a listing archives the product (an archived product cannot be bought on any sales channel)
and sets its quantity to 0, so un-archiving it by mistake cannot oversell.

Access: a legacy custom app's Admin API token (``shpat_...``), or, for an app made in the Dev Dashboard
(Shopify stopped making custom apps in the admin on 2026-01-01), the client credentials grant: a token that
lasts 24 hours, cached until shortly before it expires. Webhooks are signed with the app's client secret.

Orders come by webhook (orders/create, orders/cancelled, refunds/create; see ``webhooks.py``), read here
into a ``ChannelOrder``. Money fields are the shop's currency (``shop_money``), parsed exactly.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime
from typing import Any, Iterable

from django.core.cache import cache
from django.utils.dateparse import parse_datetime

from .. import SLUG
from ..conf import current
from . import http as transport
from .base import Adapter, ChannelLine, ChannelOrder, Result, cents
from .content import Item, cut
from .http import ProviderError, TransientError, client, send, snippet

PROVIDER = "shopify"

PRODUCT_SET = """
mutation ListCopy($identifier: ProductSetIdentifiers, $input: ProductSetInput!, $synchronous: Boolean!) {
  productSet(identifier: $identifier, input: $input, synchronous: $synchronous) {
    product { id handle status onlineStoreUrl variants(first: 1) { nodes { id sku inventoryItem { id } } } }
    userErrors { field message code }
  }
}"""

PRODUCT_ARCHIVE = """
mutation EndCopy($product: ProductUpdateInput!) {
  productUpdate(product: $product) { product { id status } userErrors { field message } }
}"""

INVENTORY_SET = """
mutation ZeroCopy($input: InventorySetQuantitiesInput!, $key: String!) {
  inventorySetQuantities(input: $input) @idempotent(key: $key) {
    inventoryAdjustmentGroup { reason }
    userErrors { code field message }
  }
}"""

PUBLISH = """
mutation PublishCopy($id: ID!, $input: [PublicationInput!]!) {
  publishablePublish(id: $id, input: $input) { userErrors { field message } }
}"""

FIND_BY_HANDLE = """
query FindCopy($query: String!) {
  products(first: 1, query: $query) { nodes { id handle variants(first: 1) { nodes { inventoryItem { id } } } } }
}"""

LIVE = """
query LiveCopies($cursor: String, $query: String!) {
  products(first: 100, after: $cursor, query: $query) {
    nodes { id handle variants(first: 1) { nodes { sku } } }
    pageInfo { hasNextPage endCursor }
  }
}"""

FULFILLMENT_ORDERS = """
query OpenFulfillmentOrders($id: ID!) {
  order(id: $id) {
    id
    fulfillmentOrders(first: 10) {
      nodes { id status supportedActions { action } lineItems(first: 50) { nodes { id remainingQuantity lineItem { sku } } } }
    }
  }
}"""

FULFILLMENT_CREATE = """
mutation ShipOrder($fulfillment: FulfillmentInput!) {
  fulfillmentCreate(fulfillment: $fulfillment) {
    fulfillment { id status }
    userErrors { field message }
  }
}"""

DEFAULT_OPTION = {"name": "Title", "values": [{"name": "Default Title"}]}   # one variant, no real options
DEFAULT_VALUE = [{"optionName": "Title", "name": "Default Title"}]
BINDING_TAG = {"paperback": "Paperback", "hardcover": "Hardcover", "mass_market": "Paperback", "trade_paperback": "Paperback"}


def handle_for(sku: str) -> str:
    return sku.strip().lower()


def verify(raw: bytes, signature: str | None, secret: str | None) -> bool:
    """Shopify's webhook signature: base64 HMAC-SHA256 of the raw body with the app's client secret,
    compared in constant time."""
    if not signature or not secret:
        return False
    digest = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest())
    return hmac.compare_digest(digest, signature.strip().encode())


class Shopify(Adapter):
    name = PROVIDER
    label = "Shopify"

    def __init__(self) -> None:
        self.settings = current()

    # -- the API ---------------------------------------------------------------------------------------
    @property
    def _token_key(self) -> str:
        return f"channels:shopify:token:{self.settings.shopify_store_domain}"

    def _token(self, *, fresh: bool = False) -> str:
        """The Admin API token: the legacy app's, or one from the client credentials grant (24 hours)."""
        s = self.settings
        if s.shopify_admin_token:
            return s.shopify_admin_token
        if not fresh:
            cached = cache.get(self._token_key)
            if cached:
                return cached
        with client(f"https://{s.shopify_store_domain}") as http:
            response = send(http, "POST", "/admin/oauth/access_token", provider=PROVIDER,
                            data={"grant_type": "client_credentials", "client_id": s.shopify_client_id,
                                  "client_secret": s.shopify_client_secret})
        if response.status_code != 200:
            raise ProviderError(PROVIDER, f"the client credentials were refused ({response.status_code}): is the app installed "
                                          f"on the store, in the same organization? {snippet(response)}", status=response.status_code)
        body = response.json()
        token = body.get("access_token")
        if not token:
            raise ProviderError(PROVIDER, "the token answer had no access_token")
        cache.set(self._token_key, token, max(60, int(body.get("expires_in") or 86399) - 600))
        return token

    def graphql(self, query: str, variables: dict[str, Any] | None = None, *, idempotent: bool = True) -> dict[str, Any]:
        """One GraphQL call. A throttled answer (HTTP 200 with a THROTTLED error, or 429) waits and tries
        again; a token that has expired is fetched again once."""
        s = self.settings
        url = f"/admin/api/{s.shopify_api_version}/graphql.json"
        for attempt in range(4):
            token = self._token(fresh=attempt > 0 and not s.shopify_admin_token)
            with client(f"https://{s.shopify_store_domain}", {"X-Shopify-Access-Token": token}) as http:
                response = send(http, "POST", url, provider=PROVIDER, json={"query": query, "variables": variables or {}},
                                idempotent=idempotent)
            if response.status_code == 401 and not s.shopify_admin_token and attempt == 0:
                cache.delete(self._token_key)
                continue
            if response.status_code in (401, 403):
                raise ProviderError(PROVIDER, f"the token was refused ({response.status_code}); check the app's access scopes",
                                    status=response.status_code)
            if response.status_code != 200:
                raise ProviderError(PROVIDER, f"answered {response.status_code}: {snippet(response)}", status=response.status_code)
            body = response.json()
            errors = body.get("errors") or []
            if any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in errors):
                if attempt < 3:
                    transport.sleep(_throttle_wait(body))
                    continue
                raise TransientError(PROVIDER, "throttled")
            if errors:
                raise ProviderError(PROVIDER, "; ".join(str(e.get("message")) for e in errors))
            return body.get("data") or {}
        raise TransientError(PROVIDER, "throttled")

    @staticmethod
    def _user_errors(payload: dict[str, Any] | None, what: str) -> None:
        errors = (payload or {}).get("userErrors") or []
        if errors:
            raise ProviderError(PROVIDER, f"{what}: " + "; ".join(f"{'.'.join(map(str, e.get('field') or []))} {e.get('message')}".strip()
                                                                for e in errors),
                                codes=tuple(str(e.get("code")) for e in errors if e.get("code")))

    # -- listings --------------------------------------------------------------------------------------
    def product_input(self, item: Item, *, status: str = "ACTIVE", quantity: int = 1, new: bool = False) -> dict[str, Any]:
        variant: dict[str, Any] = {
            "optionValues": DEFAULT_VALUE, "price": item.price, "sku": item.sku, "inventoryPolicy": "DENY",
            "inventoryItem": {"tracked": True, "requiresShipping": True},
            "inventoryQuantities": [{"locationId": self.settings.shopify_location_id, "name": "available", "quantity": quantity}],
        }
        if item.weight_grams:
            variant["inventoryItem"]["measurement"] = {"weight": {"value": item.weight_grams, "unit": "GRAMS"}}
        tags = [SLUG, "Used" if item.condition != "new" else "New", item.condition_label]
        tags += [t for t in (BINDING_TAG.get(item.binding or ""), "First edition" if item.first_edition else "",
                             "Signed" if item.signed else "") if t]
        tags += [cut(s, 255) for s in item.subjects[:10]]
        data: dict[str, Any] = {
            "handle": handle_for(item.sku), "title": item.headline(255), "descriptionHtml": item.description_html(),
            "vendor": cut(item.author_line or item.publisher or "Unknown", 255), "productType": "Book", "status": status,
            "tags": tags, "productOptions": [DEFAULT_OPTION], "variants": [variant],
        }
        if new and item.image_urls:   # only when it is made: sending the picture again could add it twice
            data["files"] = [{"originalSource": url, "alt": cut(item.title, 500), "contentType": "IMAGE"} for url in item.image_urls]
        return data

    def upsert(self, item: Item, listing) -> Result:
        new = not listing.external_id
        data = self.graphql(PRODUCT_SET, {"identifier": {"handle": handle_for(item.sku)}, "synchronous": True,
                                          "input": self.product_input(item, new=new)})
        payload = data.get("productSet")
        self._user_errors(payload, "the product was refused")
        product = (payload or {}).get("product") or {}
        if not product.get("id"):
            raise ProviderError(PROVIDER, "productSet answered without a product")
        variants = ((product.get("variants") or {}).get("nodes") or [{}])
        detail = {"handle": product.get("handle"), "variant_id": variants[0].get("id"),
                  "inventory_item_id": (variants[0].get("inventoryItem") or {}).get("id")}
        if new and self.settings.shopify_publication_ids:
            published = self.graphql(PUBLISH, {"id": product["id"], "input": [{"publicationId": p} for p in self.settings.shopify_publication_ids]})
            self._user_errors(published.get("publishablePublish"), "the product was made but not published")
        return Result(external_id=product["id"], external_url=product.get("onlineStoreUrl"), detail=detail)

    def _find(self, sku: str) -> tuple[str | None, str | None]:
        data = self.graphql(FIND_BY_HANDLE, {"query": f"handle:{handle_for(sku)}"})
        nodes = ((data.get("products") or {}).get("nodes")) or []
        if not nodes:
            return None, None
        variants = ((nodes[0].get("variants") or {}).get("nodes")) or [{}]
        return nodes[0]["id"], (variants[0].get("inventoryItem") or {}).get("id")

    def end(self, listing) -> Result:
        """Archive the product (that is what takes it off sale everywhere), then set its quantity to 0. A
        product deleted on Shopify counts as ended."""
        product_id, item_id = listing.external_id, (listing.detail or {}).get("inventory_item_id")
        if not product_id:
            product_id, item_id = self._find(listing.copy.sku)
            if not product_id:
                return Result(detail={"note": "no product on Shopify"})
        archived = self.graphql(PRODUCT_ARCHIVE, {"product": {"id": product_id, "status": "ARCHIVED"}})
        errors = (archived.get("productUpdate") or {}).get("userErrors") or []
        if errors and not _gone(errors):
            self._user_errors(archived.get("productUpdate"), "the product was not archived")
        detail: dict[str, Any] = {"archived": not errors}
        if item_id and not errors:
            key = f"{SLUG}-end-{listing.id}-{(listing.detail or {}).get('generation', 0)}"   # one per listing period: a retry reuses it
            try:
                zeroed = self.graphql(INVENTORY_SET, {"key": key, "input": {
                    "name": "available", "reason": "correction", "referenceDocumentUri": f"gid://{SLUG}/Copy/{listing.copy_id}",
                    "quantities": [{"inventoryItemId": item_id, "locationId": self.settings.shopify_location_id, "quantity": 0,
                                    "changeFromQuantity": None}]}})
                self._user_errors(zeroed.get("inventorySetQuantities"), "the quantity was not set to 0")
            except TransientError:
                raise
            except ProviderError as exc:   # archived is ended; a quantity left at 1 is noted, not retried forever
                detail["quantity_error"] = str(exc)
        return Result(external_id=product_id, detail=detail)

    def remote_live(self) -> Iterable[tuple[str, str | None]]:
        """Every active product this shop made (tagged with its name), with its SKU."""
        cursor = None
        while True:
            data = self.graphql(LIVE, {"cursor": cursor, "query": f'tag:"{SLUG}" AND status:active'})
            products = data.get("products") or {}
            for node in products.get("nodes") or []:
                variants = ((node.get("variants") or {}).get("nodes")) or [{}]
                sku = variants[0].get("sku") or node.get("handle")
                if sku:
                    yield sku, node.get("id")
            page = products.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                return
            cursor = page.get("endCursor")

    # -- orders ----------------------------------------------------------------------------------------
    def push_fulfilment(self, order, shipment) -> dict[str, Any]:
        """Tell Shopify the order shipped, with its tracking: only the line items this shop sent (an order
        with a copy that had gone keeps that line open on Shopify for a person to cancel)."""
        gid = (order.channel_data or {}).get("admin_graphql_api_id")
        if not gid:
            raise ProviderError(PROVIDER, f"order {order.number} has no Shopify order id")
        skus = {line.sku.lower() for line in order.lines.filter(active=True)}
        data = self.graphql(FULFILLMENT_ORDERS, {"id": gid})
        groups = []
        for fo in (((data.get("order") or {}).get("fulfillmentOrders") or {}).get("nodes")) or []:
            actions = {a.get("action") for a in fo.get("supportedActions") or []}
            if fo.get("status") not in ("OPEN", "IN_PROGRESS") or "CREATE_FULFILLMENT" not in actions:
                continue
            items = [{"id": li["id"], "quantity": li["remainingQuantity"]} for li in (fo.get("lineItems") or {}).get("nodes") or []
                     if li.get("remainingQuantity") and ((li.get("lineItem") or {}).get("sku") or "").lower() in skus]
            if items:
                groups.append({"fulfillmentOrderId": fo["id"], "fulfillmentOrderLineItems": items})
        if not groups:
            return {"skipped": "nothing left to fulfil on Shopify"}
        tracking = {"company": shipment.carrier}
        if shipment.tracking_number:
            tracking["number"] = shipment.tracking_number
        created = self.graphql(FULFILLMENT_CREATE, {"fulfillment": {"lineItemsByFulfillmentOrder": groups, "trackingInfo": tracking,
                                                                    "notifyCustomer": True}}, idempotent=False)
        payload = created.get("fulfillmentCreate")
        self._user_errors(payload, "the fulfilment was refused")
        return {"fulfillment_id": ((payload or {}).get("fulfillment") or {}).get("id")}


def _gone(errors: list[dict[str, Any]]) -> bool:
    """Shopify's answer when the product or item was deleted on Shopify: it is ended already."""
    return all("not exist" in str(e.get("message", "")).lower() or "not found" in str(e.get("message", "")).lower() for e in errors)


def _throttle_wait(body: dict[str, Any]) -> float:
    status = ((body.get("extensions") or {}).get("cost") or {}).get("throttleStatus") or {}
    needed = ((body.get("extensions") or {}).get("cost") or {}).get("requestedQueryCost") or 50
    rate = status.get("restoreRate") or 50
    available = status.get("currentlyAvailable") or 0
    return min(max((needed - available) / rate, 0.5), 10.0)


def _when(text: str | None) -> datetime | None:
    return parse_datetime(text) if text else None


def _address(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not raw:
        return None
    name = raw.get("name") or " ".join(p for p in (raw.get("first_name"), raw.get("last_name")) if p)
    return {"name": name or "", "line1": raw.get("address1") or "", "line2": raw.get("address2") or "", "city": raw.get("city") or "",
            "region": raw.get("province_code") or raw.get("province") or "", "postal_code": raw.get("zip") or "",
            "country": raw.get("country_code") or raw.get("country") or ""}


def parse_order(payload: dict[str, Any]) -> ChannelOrder:
    """An orders/create payload as a channel order. Shopify's ``shop_money`` and the order's own totals are
    in the shop's currency; the payload has no transactions, so a paid order is paid its total."""
    external_id = str(payload["id"])
    lines = [ChannelLine(sku=(li.get("sku") or "").strip() or None, price_cents=cents(li.get("price"), provider=PROVIDER),
                         quantity=int(li.get("quantity") or 1), external_line_id=str(li.get("id")), title=li.get("title") or "")
             for li in payload.get("line_items") or []]
    shipping = ((payload.get("total_shipping_price_set") or {}).get("shop_money") or {}).get("amount")
    total = cents(payload.get("total_price"), provider=PROVIDER, what="total_price")
    status = payload.get("financial_status")
    paid: int | None = None
    if status in ("paid", "partially_refunded", "refunded"):
        paid = total
    elif status == "partially_paid":
        paid = total - cents(payload.get("total_outstanding"), provider=PROVIDER)
    address = _address(payload.get("shipping_address"))
    customer = payload.get("customer") or {}
    name = (address or {}).get("name") or " ".join(p for p in (customer.get("first_name"), customer.get("last_name")) if p)
    return ChannelOrder(
        channel=PROVIDER, external_id=external_id, lines=lines, currency=(payload.get("currency") or "USD").upper(),
        # A store whose prices include tax (taxes_included) already counts it in the line prices.
        shipping_cents=cents(shipping, provider=PROVIDER),
        tax_cents=0 if payload.get("taxes_included") else cents(payload.get("total_tax"), provider=PROVIDER),
        discount_cents=cents(payload.get("total_discounts"), provider=PROVIDER), paid_cents=paid, payment_reference=external_id,
        paid_at=_when(payload.get("processed_at")), placed_at=_when(payload.get("created_at")),
        email=payload.get("email") or payload.get("contact_email") or customer.get("email") or None, name=name or "",
        phone=(payload.get("shipping_address") or {}).get("phone") or payload.get("phone") or "", shipping_address=address,
        note=f"Shopify order {payload.get('name') or external_id}",
        data={"id": external_id, "admin_graphql_api_id": payload.get("admin_graphql_api_id"), "name": payload.get("name"),
              "financial_status": status, "line_items": [{"id": line.external_line_id, "sku": line.sku} for line in lines]},
    )


def parse_refund(payload: dict[str, Any]) -> dict[str, Any]:
    """A refunds/create payload: which order, the refund's id, the money refunded (successful refund
    transactions), the SKUs that came back, and whether they go back on the shelf."""
    items = [rli for rli in payload.get("refund_line_items") or [] if int(rli.get("quantity") or 0) > 0]
    amount = sum(cents(t.get("amount"), provider=PROVIDER) for t in payload.get("transactions") or []
                 if t.get("kind") == "refund" and t.get("status") == "success")
    return {"order_id": str(payload["order_id"]), "refund_id": str(payload["id"]), "amount_cents": amount,
            "skus": [((rli.get("line_item") or {}).get("sku") or "").strip() for rli in items if (rli.get("line_item") or {}).get("sku")],
            "restock": bool(items) and all(rli.get("restock_type") != "no_restock" for rli in items)}
