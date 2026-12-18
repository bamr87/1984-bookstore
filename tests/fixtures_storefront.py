"""Fixtures for the storefront: a small public catalog, Stripe faked at its SDK calls, Stripe's webhook
signature, and a fake Claude Messages API. Nothing touches the network."""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import re
import time
from typing import Any

import httpx
import pytest
import stripe

from bookstore.catalog import organize
from bookstore.catalog import services as catalog
from bookstore.inventory import services as inventory
from bookstore.market.models import BookRarity, BookValue
from bookstore.storefront.models import ShippingRate

from .fixtures_market import card

WEBHOOK_SECRET = "whsec_test_secret"
_ids = itertools.count(1)


@pytest.fixture
def store(settings) -> dict[str, Any]:
    """Emma (two copies for sale, rare, on a public shelf and in a private one, with a market value the
    public must never see and its inventory card); The Waves (sold out); and an author and subject each.
    The cache starts empty: the home page and the facets are kept in it for a few minutes."""
    from django.core.cache import cache

    cache.clear()
    emma = catalog.add_book(title="Emma", authors=["Jane Austen"], publisher="John Murray", published_year=1815,
                            subjects=["Fiction", "Courtship"], description="A comedy of manners in Highbury.", binding="trade_paperback",
                            cover_url="https://covers.openlibrary.org/b/id/1-M.jpg")
    waves = catalog.add_book(title="The Waves", authors=["Virginia Woolf"], published_year=1931, subjects=["Fiction"])
    organize.tag(emma, "Brit")
    organize.create_collection("Austen shelf", "Every Austen in the shop", public=True)
    organize.add_to_collection("Austen shelf", emma)
    organize.create_collection("Staff picks", public=False)
    organize.add_to_collection("Staff picks", emma, waves)
    a, b = inventory.receive(emma, quantity=2, price_cents=1250, condition="very_good", first_edition=True,
                             condition_notes="Light foxing", location="Fiction/British/A-F", cost_cents=300)
    (w,) = inventory.receive(waves, price_cents=900)
    inventory.sell(w["sku"])
    BookValue.objects.create(book_id=emma, value_cents=4321, basis="edition", confidence="high", explanation="private")
    BookRarity.objects.create(book_id=emma, score=80, level="rare")
    scan = card(emma, page=77, title="EMMA", author="Austen, Jane", publisher="Murray", list_price="2.95", list_price_cents=295,
                cost_cents=150, section="Brit", received=[{"date": "3-81", "date_iso": "1981-03", "quantity": 1}])
    return {"emma": emma, "waves": waves, "a": a["sku"], "b": b["sku"], "w": w["sku"], "scan": scan}


# ---------------------------------------------------------------- Stripe

def signature(payload: bytes, secret: str = WEBHOOK_SECRET, at: int | None = None) -> str:
    """Stripe's ``Stripe-Signature`` header: ``t=<time>,v1=<HMAC-SHA256 of "<time>.<payload>">``."""
    at = at or int(time.time())
    mac = hmac.new(secret.encode(), f"{at}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={at},v1={mac}"


class FakeStripe:
    """Stripe's SDK calls the shop makes, recorded; sessions and refunds made up."""

    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []
        self.expired: list[str] = []
        self.refunds: list[dict[str, Any]] = []
        self.fail_refunds = False
        self.fail_sessions = False
        self.status: dict[str, str] = {}

    def create_session(self, **params):
        if self.fail_sessions:
            raise stripe.APIConnectionError("no network in tests")
        sid = f"cs_test_{next(_ids)}"
        self.sessions.append({"id": sid, **params})
        return stripe.checkout.Session.construct_from({"id": sid, "url": f"https://checkout.stripe.com/c/pay/{sid}", "status": "open"}, "sk")

    def expire_session(self, session_id, **params):
        if self.status.get(session_id) == "complete":
            raise stripe.InvalidRequestError("Only open sessions can be expired", None)
        self.expired.append(session_id)
        self.status[session_id] = "expired"
        return stripe.checkout.Session.construct_from({"id": session_id, "status": "expired"}, "sk")

    def retrieve_session(self, session_id, **params):
        return stripe.checkout.Session.construct_from({"id": session_id, "status": self.status.get(session_id, "open")}, "sk")

    def create_refund(self, **params):
        if self.fail_refunds:
            raise stripe.CardError("the charge cannot be refunded", None, "charge_already_refunded")
        rid = f"re_test_{next(_ids)}"
        self.refunds.append({"id": rid, **params})
        return stripe.Refund.construct_from({"id": rid, "amount": params.get("amount"), "status": "succeeded"}, "sk")


@pytest.fixture
def stripe_on(settings, monkeypatch) -> FakeStripe:
    """Checkout open (all three Stripe keys), a Media Mail rate, and Stripe's SDK answered by ``FakeStripe``."""
    settings.SHOP = settings.SHOP.override(stripe_secret_key="sk_test_123", stripe_publishable_key="pk_test_123",
                                           stripe_webhook_secret=WEBHOOK_SECRET, site_url="https://shop.example")
    ShippingRate.objects.create(name="Media Mail", base_cents=400, per_item_cents=100, min_days=2, max_days=8)
    ShippingRate.objects.create(name="Priority", base_cents=900, per_item_cents=0, min_days=1, max_days=3, countries="US")
    ShippingRate.objects.create(name="Canada Post", base_cents=1500, countries="CA")
    fake = FakeStripe()
    monkeypatch.setattr(stripe.checkout.Session, "create", fake.create_session)
    monkeypatch.setattr(stripe.checkout.Session, "expire", fake.expire_session)
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", fake.retrieve_session)
    monkeypatch.setattr(stripe.Refund, "create", fake.create_refund)
    return fake


def session_event(session: dict[str, Any], kind: str = "checkout.session.completed", *, event_id: str | None = None,
                  payment_intent: str = "pi_test_1", amount_total: int | None = None, shipping: int = 600, tax: int = 0,
                  payment_status: str = "paid") -> dict[str, Any]:
    """A Stripe event about a Checkout Session the fake made, as Stripe's API version puts it."""
    items = sum(line["price_data"]["unit_amount"] for line in session["line_items"])
    total = items + shipping + tax if amount_total is None else amount_total
    return {"id": event_id or f"evt_{next(_ids)}", "type": kind, "data": {"object": {
        "id": session["id"], "object": "checkout.session", "status": "complete" if kind.endswith("completed") else "expired",
        "payment_status": payment_status if kind.endswith("completed") else "unpaid", "amount_total": total,
        "payment_intent": payment_intent, "metadata": session["metadata"], "client_reference_id": session["client_reference_id"],
        "total_details": {"amount_shipping": shipping, "amount_tax": tax, "amount_discount": 0},
        "customer_details": {"email": "reader@example.com", "name": "Ada Reader", "phone": None},
        "collected_information": {"shipping_details": {"name": "Ada Reader", "address": {
            "line1": "1 Victory Mansions", "line2": None, "city": "Springfield", "state": "IL", "postal_code": "62701", "country": "US"}}},
    }}}


@pytest.fixture
def deliver(client):
    """Post an event to /webhooks/stripe, signed (or not)."""
    def post(event: dict[str, Any], *, secret: str = WEBHOOK_SECRET, sign: bool = True):
        body = json.dumps(event).encode()
        headers = {"HTTP_STRIPE_SIGNATURE": signature(body, secret)} if sign else {}
        return client.post("/webhooks/stripe", data=body, content_type="application/json", **headers)

    return post


# ---------------------------------------------------------------- the Claude Messages API

class FakeClaude:
    """The Messages API: answers in the requested JSON, citing the first book in the prompt, with usage."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.stop_reason = "end_turn"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})
        body = json.loads(request.content)
        ids = re.findall(r"^\[(\d+)\]", body["messages"][0]["content"], re.M)
        answer = {"answer": f"Try [{ids[0]}], a comedy of manners.", "book_ids": [int(ids[0])]} if ids else {"answer": "", "book_ids": []}
        content = [] if self.stop_reason == "refusal" else [{"type": "text", "text": json.dumps(answer)}]
        return httpx.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"], "content": content,
                                         "stop_reason": self.stop_reason, "usage": {"input_tokens": 1200, "output_tokens": 80,
                                                                                    "cache_read_input_tokens": 0}})


@pytest.fixture
def claude(settings, monkeypatch) -> FakeClaude:
    """The public Ask on the Claude API (BOOKSTORE_CHAT_PROVIDER=anthropic), answered by ``FakeClaude``."""
    from bookstore.core import llm

    settings.SHOP = settings.SHOP.override(chat_provider="anthropic", anthropic_api_key="sk-ant-test", chat_model="claude-haiku-5-5",
                                           ollama_url=None, ask_price_in=10, ask_price_out=50)
    fake = FakeClaude()
    monkeypatch.setattr(llm, "anthropic", lambda s: llm.Anthropic(s, client=httpx.Client(transport=httpx.MockTransport(fake.handler))))
    return fake
