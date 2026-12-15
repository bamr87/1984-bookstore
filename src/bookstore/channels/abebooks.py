"""AbeBooks, through its seller APIs: XML over HTTPS (https://www.abebooks.com/developer/).

Listings: the Inventory Update API. A copy is a book whose ``vendorBookID`` is its SKU; ``add`` replaces the
whole book (so a retry is harmless and every field is always sent), ``delete`` ends it. Orders: the Order
Update API. ``getAllNewOrders`` answers the same orders until they change status, so polling them again is
safe: an order is imported once (unique per channel and order id). AbeBooks takes the buyer's card when the
seller marks the order shipped; a Seller Direct order is accepted with ``availabilityConfirmed``.

Credentials: the seller's user name and a classic API key (the ``<password>`` element). AbeBooks also offers
signed requests (``Abe-*`` headers); they are not used here.

Details the public documentation leaves open are each behind one function, named for what they assume:
``order_endpoint`` (the port), ``deleted_already`` (deleting a book that is not there), ``status_word``
(the case of order statuses), ``request_error_transient`` (which server codes are worth retrying).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

from ..conf import current
from .base import Adapter, ChannelLine, ChannelOrder, Result, cents
from .content import Item, cut
from .http import ProviderError, TransientError, client, send, snippet

PROVIDER = "abebooks"
INVENTORY_URL = "https://inventoryupdate.abebooks.com:10027/"
SUCCESS = "600"
CONDITIONS = {"new": "New", "fine": "Fine", "very_good": "Very Good", "good": "Good", "fair": "Fair", "poor": "Poor"}
HARD = {"hardcover", "library_binding", "board"}
SOFT = {"paperback", "mass_market", "trade_paperback", "spiral"}


def order_endpoint() -> str:
    """The Order Update API's address. Its overview page gives port 10003; its request-signing page shows
    10027. This uses the overview's, for unsigned requests."""
    return "https://orderupdate.abebooks.com:10003/"


def deleted_already(code: str) -> bool:
    """What a ``delete`` of a book that is not in the inventory answers is not documented: 601 (book id not
    valid) and 603 (illegal transaction) are read as "it is not there", which is the end wanted."""
    return code in {"601", "603"}


def status_word(status: str) -> str:
    """Order statuses as sent: the documentation's tables capitalise them, its examples do not."""
    return status


def request_error_transient(code: str) -> bool:
    """Server-level codes worth trying again later: database or network down, an unhandled error (nothing was
    applied), an external server unavailable."""
    return code in {"100", "103", "105", "106"}


def _text(parent: ET.Element, tag: str, value: Any, **attrs: str) -> ET.Element | None:
    if value is None or value == "":
        return None
    node = ET.SubElement(parent, tag, attrs)
    node.text = str(value)
    return node


def _flag(value: bool) -> str:
    return "true" if value else "false"


class AbeBooks(Adapter):
    name = PROVIDER
    label = "AbeBooks"

    def __init__(self) -> None:
        self.settings = current()

    # -- the API ---------------------------------------------------------------------------------------
    def _request(self, root_tag: str, action: str, version: str = "1.0") -> tuple[ET.Element, ET.Element]:
        root = ET.Element(root_tag, {"version": version})
        act = ET.SubElement(root, "action", {"name": action})
        ET.SubElement(act, "username").text = self.settings.abebooks_username
        ET.SubElement(act, "password").text = self.settings.abebooks_api_key
        return root, act

    def post(self, url: str, root: ET.Element, *, idempotent: bool = True) -> ET.Element:
        """Send a request (ISO-8859-1, as AbeBooks' examples are; other characters go as character
        references) and parse the answer. A ``requestError`` raises with its code."""
        body = ET.tostring(root, encoding="ISO-8859-1", xml_declaration=True)
        with client() as http:
            response = send(http, "POST", url, provider=PROVIDER, content=body,
                            headers={"Content-Type": "application/xml; charset=ISO-8859-1"}, idempotent=idempotent)
        if response.status_code >= 400:
            raise ProviderError(PROVIDER, f"answered {response.status_code}: {snippet(response)}", status=response.status_code)
        doc = parse_xml(response.content)
        if doc.tag == "requestError":
            code, message = doc.findtext("code") or "", doc.findtext("message") or ""
            kind = TransientError if request_error_transient(code) else ProviderError
            raise kind(PROVIDER, f"error {code}: {message}", codes=(code,))
        return doc

    # -- listings --------------------------------------------------------------------------------------
    def book(self, item: Item) -> ET.Element:
        book = ET.Element("Abebook")
        _text(book, "transactionType", "add")
        _text(book, "vendorBookID", item.sku)
        _text(book, "author", cut(item.author_line, 750))
        _text(book, "title", cut(item.title + (f": {item.subtitle}" if item.subtitle else ""), 750))
        _text(book, "publisher", cut(item.publisher or "", 750))
        _text(book, "publishYear", item.year)
        _text(book, "subject", cut(", ".join(item.subjects), 2000))
        _text(book, "price", item.price, currency=item.currency)
        kind = "hard" if item.binding in HARD else "soft" if item.binding in SOFT else None
        if kind:
            _text(book, "binding", cut(item.binding_label, 30), type=kind)
        _text(book, "bookCondition", CONDITIONS.get(item.condition, "Good"))
        if item.jacket_condition:
            _text(book, "dustJacket", "true")
            _text(book, "jacketCondition", CONDITIONS.get(item.jacket_condition))
        _text(book, "firstEdition", _flag(item.first_edition))
        _text(book, "signed", _flag(item.signed))
        _text(book, "description", cut("\n".join(item.points) + (f"\n{item.book_description}" if item.book_description else ""), 4000))
        _text(book, "isbn", item.isbn13 or item.isbn10)
        ET.SubElement(book, "quantity", {"amount": "1"})
        if item.weight_grams:
            _text(book, "weight", f"{item.weight_grams}.00", unit="GRAMS")
        if item.image_urls:
            pictures = ET.SubElement(book, "pictureList")
            for url in item.image_urls[:20]:
                _text(pictures, "pictureURL", url)
        return book

    def _send_books(self, books: list[ET.Element]) -> dict[str, tuple[str, str]]:
        root, _ = self._request("inventoryUpdateRequest", "bookupdate")
        book_list = ET.SubElement(root, "AbebookList")
        book_list.extend(books)
        doc = self.post(INVENTORY_URL, root)
        answers = {}
        for answer in doc.iter("Abebook"):
            answers[answer.findtext("vendorBookID") or ""] = (answer.findtext("code") or "", answer.findtext("message") or "")
        return answers

    def upsert(self, item: Item, listing) -> Result:
        code, message = self._send_books([self.book(item)]).get(item.sku, ("", "no answer for this book"))
        if code != SUCCESS:
            raise ProviderError(PROVIDER, f"the book was refused ({code}): {message}", codes=(code,))
        return Result(external_id=item.sku, detail={})

    def end(self, listing) -> Result:
        sku = listing.copy.sku
        book = ET.Element("Abebook")
        _text(book, "transactionType", "delete")
        _text(book, "vendorBookID", sku)
        code, message = self._send_books([book]).get(sku, ("", "no answer for this book"))
        if code == SUCCESS:
            return Result(external_id=sku)
        if deleted_already(code):
            return Result(external_id=sku, detail={"note": f"not on AbeBooks ({code})"})
        raise ProviderError(PROVIDER, f"the delete was refused ({code}): {message}", codes=(code,))

    # -- orders ----------------------------------------------------------------------------------------
    def fetch_orders(self) -> list[ET.Element]:
        """Every order waiting for the seller (status "seller notified"), 500 at a time."""
        orders: list[ET.Element] = []
        offset = 0
        while True:
            root, _ = self._request("orderUpdateRequest", "getAllNewOrders", version="1.3")
            _text(root, "limit", 500)
            _text(root, "offset", offset)
            page = list(self.post(order_endpoint(), root).iter("purchaseOrder"))
            orders += page
            if len(page) < 500:
                return orders
            offset += len(page)

    def update_order(self, order_id: str, statuses: dict[str, str], *, company: str = "", tracking: str = "") -> None:
        """Set each item's status (every item of the order needs one), with the shipment's carrier and
        tracking when it shipped."""
        root, _ = self._request("orderUpdateRequest", "update", version="1.3")
        po = ET.SubElement(root, "purchaseOrder", {"id": order_id})
        if company or tracking:
            shipping = ET.SubElement(po, "shipping")
            _text(shipping, "company", cut(company, 25))
            _text(shipping, "trackingCode", tracking[:200])
        items = ET.SubElement(po, "purchaseOrderItemList")
        for item_id, status in statuses.items():
            item = ET.SubElement(items, "purchaseOrderItem", {"id": item_id})
            _text(item, "status", status_word(status))
        self.post(order_endpoint(), root, idempotent=False)

    def accept(self, order: ChannelOrder, taken: set[str]) -> bool:
        """Accept a Seller Direct order whose every item this shop took (``taken``: the SKUs on the order
        here). A card order has no accepting step (marking it shipped charges the card), and an order with an
        item that had gone is left for a person."""
        data = order.data
        if data.get("purchase_method") != "SD" or not all(i.get("sku") in taken for i in data.get("items") or []):
            return False
        self.update_order(order.external_id, {i["id"]: "availabilityConfirmed" for i in data["items"]})
        return True

    def push_fulfilment(self, order, shipment) -> dict[str, Any]:
        """Mark the items this shop sent as shipped, with the carrier and tracking number. Marking shipped is
        also when AbeBooks takes the buyer's card."""
        skus = {line.sku for line in order.lines.filter(active=True)}
        items = {i["id"]: "Shipped" for i in (order.channel_data or {}).get("items") or [] if i.get("sku") in skus}
        if not items:
            raise ProviderError(PROVIDER, f"order {order.number} has no AbeBooks items to mark shipped")
        self.update_order(order.external_id, items, company=shipment.carrier, tracking=shipment.tracking_number)
        return {"items": sorted(items)}


def parse_xml(content: bytes) -> ET.Element:
    """An answer from AbeBooks. A document type is refused outright: AbeBooks sends none, and entity
    declarations are how XML parsers are attacked."""
    if b"<!DOCTYPE" in content or b"<!ENTITY" in content:
        raise ProviderError(PROVIDER, "the answer declared a document type; refused")
    try:
        return ET.fromstring(content)
    except ET.ParseError as exc:
        raise ProviderError(PROVIDER, f"the answer is not XML: {exc}") from exc


def _order_date(po: ET.Element) -> datetime | None:
    date, time = po.find("orderDate/date"), po.find("orderDate/time")
    try:
        parts = [int(date.findtext(k) or 0) for k in ("year", "month", "day")] if date is not None else []
        clock = [int(time.findtext(k) or 0) for k in ("hour", "minute", "second")] if time is not None else [0, 0, 0]
        return datetime(*parts, *clock, tzinfo=UTC) if parts and parts[0] else None
    except ValueError:
        return None


def parse_order(po: ET.Element) -> ChannelOrder:
    """A ``purchaseOrder`` as a channel order. Each item's ``book/vendorKey`` is the SKU sent as
    ``vendorBookID``. AbeBooks takes card payment (``CC``) for the shop, so a card order counts as paid; a
    Seller Direct order (``SD``) is paid to the shop directly, later."""
    order_id = po.get("id") or ""
    items, lines = [], []
    for poi in po.iter("purchaseOrderItem"):
        sku = (poi.findtext("book/vendorKey") or "").strip() or None
        price = cents(poi.findtext("book/price"), provider=PROVIDER)
        lines.append(ChannelLine(sku=sku, price_cents=price, external_line_id=poi.get("id"), title=poi.findtext("book/title") or ""))
        items.append({"id": poi.get("id"), "sku": sku})
    totals = po.find("orderTotals")

    def total(tag: str) -> int:
        return cents(totals.findtext(tag) if totals is not None else None, provider=PROVIDER, what=tag)

    method = (po.findtext("purchaseMethod") or "").strip().upper()
    address = po.find("buyer/mailingAddress")

    def field(tag: str) -> str:
        return ((address.findtext(tag) if address is not None else "") or "").strip()

    currency = (totals.find("total").get("currency") if totals is not None and totals.find("total") is not None else None) or "USD"
    return ChannelOrder(
        channel=PROVIDER, external_id=order_id, lines=lines, currency=currency.upper(), shipping_cents=total("shipping") + total("handling"),
        tax_cents=total("tax") + total("gst"), paid_cents=total("total") if method == "CC" else None, payment_reference=order_id,
        placed_at=_order_date(po), paid_at=_order_date(po) if method == "CC" else None,
        email=(po.findtext("buyer/email") or "").strip() or None, name=field("name"), phone=field("phone"),
        shipping_address={"name": field("name"), "line1": field("street"), "line2": field("street2"), "city": field("city"),
                          "region": field("region"), "postal_code": field("code"), "country": field("country")} if address is not None else None,
        note=f"AbeBooks order {order_id}" + (f": {po.findtext('specialInstructions').strip()}" if (po.findtext("specialInstructions") or "").strip() else ""),
        data={"purchase_order_id": order_id, "purchase_method": method, "items": items},
    )
