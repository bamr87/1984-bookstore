"""Exports: the catalog and the copies as CSV, from the code and over the API."""

from __future__ import annotations

import csv
import io

from bookstore.catalog import exports, organize
from bookstore.inventory import services as inventory

from .fixtures_search import *  # noqa: F403
from .fixtures_search import rarity, value


def _read(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def test_books_csv(shop):
    inventory.receive(shop["emma"], quantity=2, price_cents=450)
    organize.tag(shop["emma"], "signed", "Brit")
    value(shop["emma"], 650, base_cents=1984, confidence="high")
    rarity(shop["emma"], 61, "scarce")
    buffer = io.StringIO()
    assert exports.export_books(buffer) == 3
    rows = _read(buffer.getvalue())
    assert list(rows[0]) == exports.BOOK_FIELDS
    assert [r["title"] for r in rows] == ["Emma", "Selected Essays", "The Waves"]   # by title, "The" set aside
    emma = rows[0]
    assert (emma["id"], emma["isbn13"], emma["authors"], emma["subjects"], emma["tags"]) == (
        str(shop["emma"]), "9780141439587", "Jane Austen", "Fiction; Love stories", "brit; signed")
    assert (emma["in_stock"], emma["verified"], emma["estimated_value"], emma["base_price"], emma["total"]) == ("2", "no", "6.50", "19.84", "26.34")
    assert (emma["value_basis"], emma["value_confidence"], emma["rarity"], emma["rarity_score"]) == ("edition", "high", "scarce", "61")
    assert rows[2]["publisher"] == "Hogarth Press" and rows[2]["estimated_value"] == "" and rows[2]["isbn13"] == ""


def test_copies_csv(shop):
    a, b = inventory.receive(shop["waves"], quantity=2, price_cents=800, cost_cents=200, location="Fiction",
                             acquired_at="2025-01-01T00:00:00Z", signed=True, condition_notes="Jacket chipped")
    inventory.sell(a["sku"], sold_at="2026-11-02T10:00:00Z")
    buffer = io.StringIO()
    assert exports.export_copies(buffer) == 2
    rows = _read(buffer.getvalue())
    assert list(rows[0]) == exports.COPY_FIELDS and exports.COPY_FIELDS[-5:] == [
        "condition_notes", "jacket_condition", "first_edition", "signed", "weight_grams"]
    sold = rows[0]
    assert (sold["sku"], sold["status"], sold["price"], sold["cost"], sold["location"]) == (a["sku"], "sold", "8.00", "2.00", "Fiction")
    assert (sold["acquired_at"], sold["sold_at"], sold["authors"]) == ("2025-01-01T00:00:00Z", "2026-11-02T10:00:00Z", "Virginia Woolf")
    assert (sold["signed"], sold["first_edition"], sold["condition_notes"], sold["weight_grams"]) == ("yes", "no", "Jacket chipped", "")
    only = io.StringIO()
    assert exports.export_copies(only, status="in_stock") == 1 and b["sku"] in only.getvalue() and a["sku"] not in only.getvalue()


def test_exports_over_the_api(api, shop):
    (copy,) = inventory.receive(shop["emma"], price_cents=450)
    response = api.get("/api/v1/exports/copies.csv")
    assert response.status_code == 200 and response["Content-Type"].startswith("text/csv")
    assert response["Content-Disposition"] == 'attachment; filename="copies.csv"'
    assert copy["sku"] in response.content.decode()
    books = api.get("/api/v1/exports/books.csv", HTTP_ACCEPT="text/csv")
    assert books.status_code == 200 and books.content.decode().startswith("id,isbn13,")
    missing = api.get("/api/v1/exports/stock.xlsx")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "resource.not_found"


def test_exports_need_a_staff_account(anon):
    assert anon.get("/api/v1/exports/books.csv").status_code == 401
