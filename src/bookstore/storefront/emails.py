"""The web store's email: an order's confirmation and its shipment, and the want list's two messages (confirm
your address; a copy is in). Each is a plain-text part and an HTML part from templates in
``storefront/email/``, sent through Django's mail backend (``BOOKSTORE_EMAIL_URL``).

Links in email point at ``BOOKSTORE_SITE_URL``. A guest's order page is reached by a signed link
(``order_link``): it names the order and nothing else, and it cannot be forged or edited.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings as django_settings
from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse

from .. import NAME
from ..conf import current
from ..sales import services as sales
from ..sales.models import Order

ORDER_SALT = "storefront.order"
ORDER_LINK_DAYS = 400   # a buyer may look up an order for a year and more, returns included


def absolute(path: str) -> str:
    return current().site_url + path


def order_token(order: Order) -> str:
    return signing.dumps({"o": order.id, "n": order.number}, salt=ORDER_SALT, compress=True)


def order_from_token(token: str) -> Order | None:
    try:
        data = signing.loads(token, salt=ORDER_SALT, max_age=ORDER_LINK_DAYS * 86400)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict):
        return None
    return Order.objects.filter(id=data.get("o"), number=data.get("n")).first()


def order_link(order: Order) -> str:
    return absolute(reverse("storefront:order", args=[order_token(order)]))


def send(template: str, to: str, subject: str, context: dict[str, Any]) -> None:
    context = {"SHOP_NAME": NAME, "SITE_URL": current().site_url, **context}
    text = render_to_string(f"storefront/email/{template}.txt", context)
    html = render_to_string(f"storefront/email/{template}.html", context)
    message = EmailMultiAlternatives(subject, text, django_settings.DEFAULT_FROM_EMAIL, [to])
    message.attach_alternative(html, "text/html")
    message.send()


def _order_context(order: Order) -> dict[str, Any]:
    data = sales.order_dict(order)
    data["lines"] = [line for line in data["lines"] if line["active"] or line["returned_at"]]
    return {"order": data, "link": order_link(order), "shipments": data["shipments"]}


def order_confirmation(order: Order) -> None:
    send("order_confirmation", order.email, f"Your order {order.number} from {NAME}", _order_context(order))


def order_shipped(order: Order) -> None:
    send("order_shipped", order.email, f"Your order {order.number} is on its way", _order_context(order))


def want_confirm(want, title: str) -> None:
    send("want_confirm", want.email, f"Confirm: tell me when {NAME} has {title}"[:200], {
        "title": title, "confirm": absolute(reverse("storefront:want-confirm", args=[want.token])),
        "stop": absolute(reverse("storefront:want-stop", args=[want.token]))})


def want_available(want, book: dict[str, Any]) -> None:
    send("want_available", want.email, f"{book['title']} is in stock at {NAME}"[:200], {
        "book": book, "url": absolute(reverse("storefront:book", args=[book["id"], book["slug"]])),
        "stop": absolute(reverse("storefront:want-stop", args=[want.token]))})
