"""eBay, through the Sell Inventory API (listings) and the Fulfillment API (orders, shipments).

A copy is an inventory item (its SKU, the book's title, description, aspects, ISBN and picture, its grade as
eBay's book condition, quantity 1) and one fixed-price offer (the shop's three business policies, the books
category, the price, the shop's location), published as a listing. Both calls replace what was there, so a
retry is harmless. Ending a listing withdraws the offer (the listing ends; the offer stays, unpublished, to
be published again if the copy comes back) and sets the item's quantity to 0.

Access is the seller's OAuth user token, made from ``BOOKSTORE_EBAY_REFRESH_TOKEN`` with the app's key pair
and cached until shortly before its two hours run out. Orders are polled (``poll_orders``, every 5 minutes)
by last-modified date; eBay collects and remits US sales tax itself, so an order records the shop's share:
the items, less discounts, plus shipping.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Any, Iterable
from urllib.parse import quote

import httpx
from django.core.cache import cache
from django.utils.dateparse import parse_datetime

from ..conf import current
from .base import Adapter, ChannelLine, ChannelOrder, Result, cents
from .content import Item, cut
from .http import ProviderError, TransientError, client, send, snippet

PROVIDER = "ebay"
HOSTS = {"production": "https://api.ebay.com", "sandbox": "https://api.sandbox.ebay.com"}
WEB = {"production": "https://www.ebay.com", "sandbox": "https://sandbox.ebay.com"}
SCOPES = " ".join(f"https://api.ebay.com/oauth/api_scope/{s}" for s in ("sell.inventory", "sell.fulfillment"))
# The shop's grades as eBay's book conditions (ids 1000, 2750, 4000, 5000, 6000).
CONDITIONS = {"new": "NEW", "fine": "LIKE_NEW", "very_good": "USED_VERY_GOOD", "good": "USED_GOOD", "fair": "USED_ACCEPTABLE",
              "poor": "USED_ACCEPTABLE"}
DESCRIBED = {"USED_VERY_GOOD", "USED_GOOD", "USED_ACCEPTABLE"}   # eBay ignores a condition description on new and like-new
LANGUAGES = {"en": "English", "eng": "English", "fr": "French", "fre": "French", "fra": "French", "de": "German", "ger": "German",
             "deu": "German", "es": "Spanish", "spa": "Spanish", "it": "Italian", "ita": "Italian", "la": "Latin", "lat": "Latin"}
CARRIERS = {"usps": "USPS", "ups": "UPS", "fedex": "FedEx", "dhl": "DHL", "canada post": "CanadaPost", "royal mail": "RoyalMail"}


def withdrawn_already(codes: Iterable[str]) -> bool:
    """eBay's answer to withdrawing an offer whose listing has already ended or sold out. Not documented
    for that case: 25713 ("This Offer is not available") is what sellers report, so it counts as ended."""
    return "25713" in set(codes)


def carrier_code(carrier: str) -> str:
    """The shop's carrier name as eBay's shipping carrier code (unknown carriers go as written)."""
    text = (carrier or "").strip()
    return CARRIERS.get(text.lower(), re.sub(r"[^A-Za-z0-9]", "", text) or "Other")


class Ebay(Adapter):
    name = PROVIDER
    label = "eBay"

    def __init__(self) -> None:
        self.settings = current()
        self.host = HOSTS[self.settings.ebay_env]

    # -- the API ---------------------------------------------------------------------------------------
    @property
    def _token_key(self) -> str:
        who = hashlib.sha256((self.settings.ebay_client_id or "").encode()).hexdigest()[:12]
        return f"channels:ebay:token:{self.settings.ebay_env}:{who}"

    def _token(self) -> str:
        cached = cache.get(self._token_key)
        if cached:
            return cached
        s = self.settings
        with client(self.host) as http:
            response = send(http, "POST", "/identity/v1/oauth2/token", provider=PROVIDER,
                            auth=httpx.BasicAuth(s.ebay_client_id or "", s.ebay_client_secret or ""),
                            data={"grant_type": "refresh_token", "refresh_token": s.ebay_refresh_token, "scope": SCOPES})
        if response.status_code != 200:
            raise ProviderError(PROVIDER, f"the refresh token was refused ({response.status_code}); it may have expired or been "
                                          f"revoked: make a new one (docs/sales-channels.md). {snippet(response)}", status=response.status_code)
        body = response.json()
        token = body.get("access_token")
        if not token:
            raise ProviderError(PROVIDER, "the token answer had no access_token")
        cache.set(self._token_key, token, max(60, int(body.get("expires_in") or 7200) - 300))
        return token

    def call(self, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None, idempotent: bool = True,
             accept: tuple[int, ...] = (200, 201, 204)) -> httpx.Response:
        """One call with the user token (fetched again once if eBay says it expired). Statuses outside
        ``accept`` raise, with eBay's error ids as ``codes``."""
        for attempt in (0, 1):
            headers = {"Authorization": f"Bearer {self._token()}", "Content-Language": "en-US", "Accept-Language": "en-US",
                       "X-EBAY-C-MARKETPLACE-ID": self.settings.ebay_marketplace}
            with client(self.host, headers) as http:
                response = send(http, method, path, provider=PROVIDER, json=json, params=params, idempotent=idempotent)
            if response.status_code == 401 and attempt == 0:
                cache.delete(self._token_key)
                continue
            break
        if response.status_code in accept:
            return response
        raise self.error(response)

    @staticmethod
    def error(response: httpx.Response) -> ProviderError:
        try:
            errors = response.json().get("errors") or []
        except ValueError:
            errors = []
        codes = tuple(str(e.get("errorId")) for e in errors if e.get("errorId") is not None)
        message = "; ".join(f"{e.get('errorId')}: {e.get('longMessage') or e.get('message')}" for e in errors) or snippet(response)
        kind = TransientError if response.status_code >= 500 or response.status_code == 429 else ProviderError
        return kind(PROVIDER, f"answered {response.status_code}: {message}", status=response.status_code, codes=codes)

    # -- listings --------------------------------------------------------------------------------------
    def inventory_item(self, item: Item) -> dict[str, Any]:
        condition = CONDITIONS.get(item.condition, "USED_GOOD")
        aspects: dict[str, list[str]] = {"Book Title": [cut(item.title, 65)]}
        if item.authors:
            aspects["Author"] = [cut(a, 65) for a in item.authors[:3]]
        if LANGUAGES.get((item.language or "").lower()):
            aspects["Language"] = [LANGUAGES[(item.language or "").lower()]]
        if item.binding_label:
            aspects["Format"] = [item.binding_label]
        if item.publisher:
            aspects["Publisher"] = [cut(item.publisher, 65)]
        if item.year:
            aspects["Publication Year"] = [str(item.year)]
        if item.first_edition:
            aspects["Edition"] = ["First Edition"]
        if item.signed:
            aspects["Signed"] = ["Yes"]
        product: dict[str, Any] = {"title": item.headline(80), "description": cut(item.description_text(), 4000), "aspects": aspects,
                                   "imageUrls": item.image_urls}
        if item.isbn13:
            product["isbn"] = [item.isbn13]
        body: dict[str, Any] = {"availability": {"shipToLocationAvailability": {"quantity": 1}}, "condition": condition, "product": product}
        if condition in DESCRIBED and len(item.points) > 1:
            body["conditionDescription"] = cut("; ".join(item.points[1:]), 1000)
        if item.weight_grams:
            body["packageWeightAndSize"] = {"weight": {"value": item.weight_grams, "unit": "GRAM"}}
        return body

    def offer(self, item: Item) -> dict[str, Any]:
        s = self.settings
        return {"sku": item.sku, "marketplaceId": s.ebay_marketplace, "format": "FIXED_PRICE", "availableQuantity": 1,
                "categoryId": s.ebay_category_id, "listingDescription": item.description_html(), "listingDuration": "GTC",
                "listingPolicies": {"fulfillmentPolicyId": s.ebay_fulfillment_policy_id, "paymentPolicyId": s.ebay_payment_policy_id,
                                    "returnPolicyId": s.ebay_return_policy_id},
                "pricingSummary": {"price": {"value": item.price, "currency": item.currency}},
                "merchantLocationKey": s.ebay_merchant_location_key}

    def find_offer(self, sku: str) -> dict[str, Any] | None:
        response = self.call("GET", "/sell/inventory/v1/offer", params={"sku": sku, "marketplace_id": self.settings.ebay_marketplace},
                             accept=(200, 404))
        if response.status_code == 404:
            return None
        offers = [o for o in response.json().get("offers") or [] if o.get("format", "FIXED_PRICE") == "FIXED_PRICE"]
        return offers[0] if offers else None

    def upsert(self, item: Item, listing) -> Result:
        path = f"/sell/inventory/v1/inventory_item/{quote(item.sku, safe='')}"
        self.call("PUT", path, json=self.inventory_item(item))
        body = self.offer(item)
        found = self.find_offer(item.sku)
        if found:
            offer_id = found["offerId"]
            self.call("PUT", f"/sell/inventory/v1/offer/{offer_id}", json=body)
        else:
            try:
                offer_id = self.call("POST", "/sell/inventory/v1/offer", json=body, idempotent=False).json()["offerId"]
            except TransientError:
                raise
            except ProviderError:
                found = self.find_offer(item.sku)   # made by an earlier attempt whose answer was lost
                if not found:
                    raise
                offer_id = found["offerId"]
                self.call("PUT", f"/sell/inventory/v1/offer/{offer_id}", json=body)
        listing_id = ((found or {}).get("listing") or {}).get("listingId") if (found or {}).get("status") == "PUBLISHED" else None
        if not listing_id:
            listing_id = self.call("POST", f"/sell/inventory/v1/offer/{offer_id}/publish", idempotent=False).json().get("listingId")
        return Result(external_id=str(offer_id), external_url=f"{WEB[self.settings.ebay_env]}/itm/{listing_id}" if listing_id else None,
                      detail={"listing_id": listing_id})

    def end(self, listing) -> Result:
        sku = listing.copy.sku
        offer_id = listing.external_id
        if not offer_id:
            found = self.find_offer(sku)
            offer_id = found and found.get("offerId")
        detail: dict[str, Any] = {}
        if offer_id:
            response = self.call("POST", f"/sell/inventory/v1/offer/{offer_id}/withdraw", accept=(200, 204, 400, 404))
            if response.status_code in (400, 404):
                error = self.error(response)
                if response.status_code == 400 and not withdrawn_already(error.codes):
                    raise error
                detail["note"] = "already ended on eBay"
        detail["quantity_zeroed"] = self._zero(sku)
        return Result(external_id=str(offer_id) if offer_id else None, detail=detail)

    def _zero(self, sku: str) -> bool:
        """The item's quantity to 0 (bulkUpdatePriceQuantity), so the reconcile run does not see it as live.
        The withdrawal already ended the listing: a refusal here is noted, not raised."""
        try:
            response = self.call("POST", "/sell/inventory/v1/bulk_update_price_quantity",
                                 json={"requests": [{"sku": sku, "shipToLocationAvailability": {"quantity": 0}}]})
        except TransientError:
            raise
        except ProviderError:
            return False
        answers = (response.json().get("responses") or [{}]) if response.content else [{}]
        return all(int(a.get("statusCode") or 200) < 300 for a in answers)

    def remote_live(self) -> Iterable[tuple[str, str | None]]:
        """Every inventory item with stock: an item withdrawn here has quantity 0."""
        offset = 0
        while True:
            response = self.call("GET", "/sell/inventory/v1/inventory_item", params={"limit": 100, "offset": offset})
            body = response.json()
            items = body.get("inventoryItems") or []
            for entry in items:
                quantity = ((entry.get("availability") or {}).get("shipToLocationAvailability") or {}).get("quantity") or 0
                if quantity > 0 and entry.get("sku"):
                    yield entry["sku"], None
            if not body.get("next") or not items:
                return
            offset += len(items)

    # -- orders ----------------------------------------------------------------------------------------
    def fetch_orders(self, since: datetime) -> list[dict[str, Any]]:
        """Orders created or changed since ``since`` (eBay's ``lastmodifieddate`` filter), every page."""
        stamp = stamp_of(since)
        orders: list[dict[str, Any]] = []
        offset = 0
        while True:
            body = self.call("GET", "/sell/fulfillment/v1/order",
                             params={"filter": f"lastmodifieddate:[{stamp}..]", "limit": 200, "offset": offset}).json()
            page = body.get("orders") or []
            orders += page
            if not body.get("next") or not page:
                return orders
            offset += len(page)

    def push_fulfilment(self, order, shipment) -> dict[str, Any]:
        """createShippingFulfillment for the line items this shop sent, with the carrier and tracking number
        (eBay takes letters and digits only). Sent again, it replaces the tracking: harmless."""
        order_id = (order.channel_data or {}).get("orderId") or order.external_id
        skus = {line.sku for line in order.lines.filter(active=True)}
        items = [{"lineItemId": li["lineItemId"], "quantity": 1} for li in (order.channel_data or {}).get("line_items") or []
                 if li.get("sku") in skus and li.get("lineItemId")]
        if not items:
            raise ProviderError(PROVIDER, f"order {order.number} has no eBay line items to mark shipped")
        body: dict[str, Any] = {"lineItems": items, "shippedDate": stamp_of(shipment.shipped_at)}
        tracking = re.sub(r"[^A-Za-z0-9]", "", shipment.tracking_number or "")
        if tracking:
            body["shippingCarrierCode"], body["trackingNumber"] = carrier_code(shipment.carrier), tracking
        response = self.call("POST", f"/sell/fulfillment/v1/order/{quote(order_id, safe='')}/shipping_fulfillment", json=body)
        return {"fulfillment_id": response.headers.get("Location", "").rsplit("/", 1)[-1] or None}


def stamp_of(when: datetime) -> str:
    """eBay's date format: ISO 8601 in UTC with milliseconds (a naive time is taken as UTC)."""
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _when(text: str | None) -> datetime | None:
    return parse_datetime(text) if text else None


def is_cancelled(order: dict[str, Any]) -> bool:
    return ((order.get("cancelStatus") or {}).get("cancelState")) == "CANCELED"


def parse_order(order: dict[str, Any]) -> ChannelOrder | None:
    """A Fulfillment API order as a channel order, or None until it is paid (an unpaid order is not a sale
    yet; the next poll sees it again when its payment changes it)."""
    if order.get("orderPaymentStatus") != "PAID" or is_cancelled(order):
        return None
    pricing = order.get("pricingSummary") or {}
    subtotal = cents(pricing.get("priceSubtotal"), provider=PROVIDER)
    discount = abs(cents(pricing.get("priceDiscount"), provider=PROVIDER))
    shipping = max(0, cents(pricing.get("deliveryCost"), provider=PROVIDER) - abs(cents(pricing.get("deliveryDiscount"), provider=PROVIDER)))
    lines = []
    for li in order.get("lineItems") or []:
        quantity = int(li.get("quantity") or 1)
        lines.append(ChannelLine(sku=(li.get("sku") or "").strip() or None, price_cents=cents(li.get("lineItemCost"), provider=PROVIDER) // quantity,
                                 quantity=quantity, external_line_id=str(li.get("lineItemId")), title=li.get("title") or ""))
    step = ((order.get("fulfillmentStartInstructions") or [{}])[0].get("shippingStep") or {})
    ship_to = step.get("shipTo") or {}
    contact = ship_to.get("contactAddress") or {}
    registration = (order.get("buyer") or {}).get("buyerRegistrationAddress") or {}
    payments = (order.get("paymentSummary") or {}).get("payments") or [{}]
    return ChannelOrder(
        channel=PROVIDER, external_id=order["orderId"], lines=lines,
        currency=((pricing.get("total") or pricing.get("priceSubtotal") or {}).get("currency") or "USD").upper(),
        shipping_cents=shipping, tax_cents=0, discount_cents=discount, paid_cents=subtotal - discount + shipping,
        payment_reference=order["orderId"], paid_at=_when(payments[0].get("paymentDate")), placed_at=_when(order.get("creationDate")),
        email=ship_to.get("email") or registration.get("email") or None, name=ship_to.get("fullName") or registration.get("fullName") or "",
        phone=((ship_to.get("primaryPhone") or {}).get("phoneNumber")) or "",
        shipping_address={"name": ship_to.get("fullName") or "", "line1": contact.get("addressLine1") or "", "line2": contact.get("addressLine2") or "",
                          "city": contact.get("city") or "", "region": contact.get("stateOrProvince") or "",
                          "postal_code": contact.get("postalCode") or "", "country": contact.get("countryCode") or ""} if contact else None,
        note=f"eBay order {order['orderId']}",
        # No eBay user id or user name is kept: an eBay account deletion then has nothing of ours to erase.
        data={"orderId": order["orderId"], "line_items": [{"lineItemId": line.external_line_id, "sku": line.sku} for line in lines]},
    )
