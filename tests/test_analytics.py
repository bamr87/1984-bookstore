"""Analytics: stock, value, sales (from orders, whatever the channel), aging and catalog quality; and the
same over the API."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from bookstore.analytics import services as analytics
from bookstore.catalog import organize
from bookstore.inventory import services as inventory
from bookstore.sales.models import Order, OrderLine

from .fixtures_search import *  # noqa: F403
from .fixtures_search import value


def test_analytics(shop):
    inventory.receive(shop["emma"], quantity=2, price_cents=450, cost_cents=100, acquired_at="2025-01-01T00:00:00Z", location="Fiction")
    inventory.receive(shop["waves"], price_cents=800, cost_cents=200)
    (sku,) = [c["sku"] for c in inventory.list_copies(book_id=shop["waves"])]
    inventory.sell(sku, sold_at="2026-11-02T10:00:00Z")
    s = analytics.summary()
    assert s["books"] == 3 and s["authors"] == 3 and s["copies"]["in_stock"] == 2 and s["copies"]["sold"] == 1
    assert s["stock_value"] == {"retail_cents": 900, "cost_cents": 200, "unpriced_copies": 0}
    assert s["sales"] == {"units": 1, "revenue_cents": 800, "margin_cents": 600, "units_with_cost": 1}
    assert s["quality"]["no_isbn"] == 2 and s["quality"]["in_stock_unshelved"] == 0 and s["quality"]["no_cover"] == 3
    assert s["average_days_in_stock"] > 365 and s["scans"] == {"pending": 0, "review": 0, "accepted": 0, "rejected": 0}
    by_subject = {r["key"]: r for r in analytics.breakdown("subject")}
    assert by_subject["Fiction"]["titles"] == 2 and by_subject["Fiction"]["in_stock"] == 2 and by_subject["Fiction"]["sold"] == 1
    by_location = {r["key"]: r for r in analytics.breakdown("location")}
    assert by_location["Fiction"]["in_stock"] == 2 and by_location["(unshelved)"]["sold"] == 1
    assert {r["key"] for r in analytics.breakdown("decade")} == {"1810s", "1930s"}
    assert {r["key"] for r in analytics.breakdown("publisher")} == {"Hogarth Press", "(unknown)"}
    assert analytics.sales_by_period() == [{"period": "2026-11", "units": 1, "revenue_cents": 800, "margin_cents": 600}]
    assert analytics.sales_by_period(period="week")[0]["period"] == "2026-W45"
    assert analytics.aging()[-1]["copies"] == 2                 # acquired 2025-01-01: a year+ ago
    assert [r["sku"] for r in analytics.slow_movers(days=300)] == [f"{shop['emma']:06d}-01", f"{shop['emma']:06d}-02"]
    assert analytics.slow_movers(days=300)[0]["days"] > 300
    assert analytics.top_sellers()[0]["title"] == "The Waves" and analytics.top_sellers(days=1) == []
    assert analytics.sell_through()[0] == {"subject": "Fiction", "sold": 1, "in_stock": 2, "rate": 0.333}
    with pytest.raises(ValueError):
        analytics.breakdown("colour")
    with pytest.raises(ValueError):
        analytics.sales_by_period(period="fortnight")


def test_returns_and_cancelled_orders_are_not_sales(shop):
    a, b, c = inventory.receive(shop["waves"], quantity=3, price_cents=800, cost_cents=200)
    inventory.sell(a["sku"])
    inventory.sell(b["sku"], price_cents=500)
    inventory.return_sale(b["sku"])                               # came back: no longer a sale
    now = datetime.now(UTC)
    cancelled = Order.objects.create(channel="web", number="W-cancelled", status="cancelled", placed_at=now, cancelled_at=now)
    OrderLine.objects.create(order=cancelled, copy_id=c["id"], book_id=shop["waves"], sku=c["sku"], title="The Waves",
                             price_cents=900, cost_cents=200, active=False)
    s = analytics.summary()
    assert s["sales"] == {"units": 1, "revenue_cents": 800, "margin_cents": 600, "units_with_cost": 1}
    assert [r["units"] for r in analytics.sales_by_period(period="day")] == [1]
    assert analytics.top_sellers() == [{"book_id": shop["waves"], "title": "The Waves", "units": 1, "revenue_cents": 800}]
    assert {r["key"]: r["sold"] for r in analytics.breakdown("author")} == {"Virginia Woolf": 1, "Jane Austen": 0, "T. S. Eliot": 0}


def test_market_value_in_the_summary_and_breakdowns(shop):
    inventory.receive(shop["emma"], quantity=2, price_cents=450)
    value(shop["emma"], 700, base_cents=1984)
    value(shop["waves"], 300, basis="similar", base_cents=1984)
    market = analytics.summary()["market"]
    assert market == {"books_valued": 2, "priced_by_market": 1, "value_cents": 1000, "base_cents": 1984, "total_cents": 1000 + 2 * 1984,
                      "in_stock_value_cents": 1400, "in_stock_total_cents": 2 * (700 + 1984)}
    by_condition = analytics.breakdown("condition")
    assert by_condition == [{"key": "good", "titles": 1, "in_stock": 2, "retail_cents": 900, "sold": 0, "value_cents": 1400,
                             "total_cents": 2 * 2684}]
    organize.tag(shop["emma"], "brit")
    assert analytics.summary()["quality"]["no_market_price"] == 2


def test_the_reports_over_the_api(api, shop):
    copies = api.post(f"/api/v1/books/{shop['emma']}/copies", {"quantity": 2, "price": "4.50", "location": "Fiction/British"},
                      format="json").json()["items"]
    sku = copies[0]["sku"]
    assert api.post(f"/api/v1/copies/{sku}/sell", {}, format="json").json()["status"] == "sold"
    moved = api.patch(f"/api/v1/copies/{copies[1]['sku']}", {"price": "5", "location": "Front Table"}, format="json").json()
    assert moved["location"] == "Front Table"
    summary = api.get("/api/v1/analytics/summary").json()
    assert summary["sales"]["revenue_cents"] == 450 and summary["copies"]["in_stock"] == 1
    assert api.get("/api/v1/analytics/breakdown?by=location").json()["items"][0]["key"] == "Front Table"
    bad = api.get("/api/v1/analytics/breakdown?by=colour")
    assert bad.status_code == 422 and bad.json()["error"]["details"][0]["field"] == "by"
    assert api.get("/api/v1/analytics/sales?period=fortnight").status_code == 422
    sales = api.get("/api/v1/analytics/sales?period=year").json()
    assert sales["period"] == "year" and sales["items"][0]["units"] == 1
    assert [b["bucket"] for b in api.get("/api/v1/analytics/aging").json()["items"]][0] == "0-30 days"
    top = api.get("/api/v1/analytics/top-sellers?days=30").json()["items"]
    assert top == [{"book_id": str(shop["emma"]), "title": "Emma", "units": 1, "revenue_cents": 450}]
    assert api.get("/api/v1/analytics/slow-movers?days=1").json()["items"] == []
    assert api.get("/api/v1/analytics/sell-through").json()["items"][0]["subject"] == "Fiction"
    assert api.get("/api/v1/analytics/slow-movers?days=0").status_code == 422


def test_reports_need_a_staff_account(anon):
    assert anon.get("/api/v1/analytics/summary").status_code == 401
