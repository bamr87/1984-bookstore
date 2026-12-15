"""The catalog and stock: books, copies and their lifecycle, locations, collections, shelving, duplicates.
(Search and analytics over them are in their own tests.)"""

import pytest
from django.db import IntegrityError, transaction

from bookstore.catalog import organize
from bookstore.catalog import services as catalog
from bookstore.catalog.services import CatalogError
from bookstore.inventory import services as inventory
from bookstore.inventory.services import InventoryError
from bookstore.sales.models import Order, OrderLine, Refund
from bookstore.sales.services import SalesError


@pytest.fixture
def shop():
    emma = catalog.add_book(title="Emma", authors=["Austen, Jane"], isbn="0141439580", published_year=1815, subjects=["Fiction", "Love stories"])
    waves = catalog.add_book(title="The Waves", authors=["Virginia Woolf"], published_year=1931, subjects=["Fiction", "Modernism"], publisher="Hogarth Press")
    eliot = catalog.add_book(title="Selected Essays", authors=["T. S. Eliot"], published_year=1932, subjects=["Literature, criticism", "History and criticism"])
    return {"emma": emma, "waves": waves, "eliot": eliot}


def test_add_and_reject_duplicates(shop):
    book = catalog.get_book(shop["emma"])
    assert book["isbn13"] == "9780141439587" and book["isbn10"] == "0141439580" and book["authors"] == ["Jane Austen"]
    with pytest.raises(CatalogError):
        catalog.add_book(title="Emma again", isbn="9780141439587")
    with pytest.raises(CatalogError):
        catalog.add_book(title="Bad", isbn="123")
    with pytest.raises(CatalogError):
        catalog.add_book(title="   ")


def test_update_and_delete(shop):
    book = catalog.update_book(shop["waves"], title="THE WAVES", authors=["Woolf, Virginia"], isbn13="9780156949606")
    assert book["title"] == "The Waves" and book["sort_title"] == "waves" and book["isbn10"] == "0156949601"
    with pytest.raises(CatalogError):
        catalog.update_book(shop["emma"], isbn13="9780156949606")
    with pytest.raises(CatalogError):
        catalog.update_book(shop["emma"], nonsense=1)
    inventory.receive(shop["eliot"])
    with pytest.raises(CatalogError):
        catalog.delete_book(shop["eliot"])
    catalog.delete_book(shop["waves"])
    assert catalog.get_book(shop["waves"]) is None


def test_search_vector_is_weighted_and_kept_current(shop):
    from django.contrib.postgres.search import SearchQuery

    from bookstore.catalog.models import Book

    def hits(words: str) -> set[int]:
        return set(Book.objects.filter(search_vector=SearchQuery(words, config=catalog.SEARCH_CONFIG)).values_list("id", flat=True))

    assert hits("austen") == {shop["emma"]} and hits("hogarth") == {shop["waves"]} and hits("9780141439587") == {shop["emma"]}
    organize.tag(shop["eliot"], "Signed")
    assert hits("signed") == {shop["eliot"]}
    catalog.update_book(shop["waves"], authors=["Leonard Woolf"])
    assert shop["waves"] in hits("leonard")


def test_copy_lifecycle_and_audit_trail(shop):
    copies = inventory.receive(shop["emma"], quantity=2, price_cents=450, cost_cents=100, condition="Very Good", location="Fiction / British")
    a, b = (c["sku"] for c in copies)
    assert a == f"{shop['emma']:06d}-01" and copies[0]["condition"] == "very_good" and copies[0]["location"] == "Fiction/British"
    inventory.move(a, "Front Table")
    inventory.set_price(a, 500)
    inventory.reserve(a, "for Ms. Bennet")
    with pytest.raises(InventoryError):
        inventory.reserve(a)
    sold = inventory.sell(a)
    assert sold["status"] == "sold" and sold["sold_at"]
    with pytest.raises(InventoryError):
        inventory.sell(a)
    assert inventory.return_sale(a)["status"] == "in_stock"
    inventory.sell(a, price_cents=400, channel="other")
    inventory.withdraw(b, "water damage")
    with pytest.raises(InventoryError):
        inventory.withdraw(b, "again")
    kinds = [e["kind"] for e in inventory.history(book_id=shop["emma"])]
    assert kinds[:4] == ["copy.withdrawn", "copy.sold", "copy.returned", "copy.sold"]
    assert kinds.count("copy.received") == 2
    with pytest.raises(InventoryError):
        inventory.receive(shop["emma"], condition="mint")
    with pytest.raises(InventoryError):
        inventory.get_copy("nope-01")


def test_a_sale_is_an_order_and_a_return_refunds_it(shop):
    (copy,) = inventory.receive(shop["waves"], price_cents=800, cost_cents=200)
    inventory.sell(copy["sku"])
    line = OrderLine.objects.get(copy_id=copy["id"])
    order = line.order
    assert order.number.startswith("S-") and order.status == "fulfilled" and order.payment_status == "paid" and order.total_cents == 800
    assert line.price_cents == 800 and line.cost_cents == 200 and line.active
    inventory.return_sale(copy["sku"])
    line.refresh_from_db()
    order.refresh_from_db()
    assert not line.active and line.returned_at and line.refund_cents == 800
    assert order.payment_status == "refunded" and Refund.objects.get(order=order).amount_cents == 800
    inventory.sell(copy["sku"], price_cents=700)                       # sold again: a new order, a new active line
    assert Order.objects.count() == 2 and OrderLine.objects.filter(copy_id=copy["id"], active=True).count() == 1


def test_the_database_refuses_a_second_active_line_for_a_copy(shop):
    (copy,) = inventory.receive(shop["waves"], price_cents=800)
    inventory.sell(copy["sku"])
    order = Order.objects.create(channel="ebay", number="E-test")
    with pytest.raises(IntegrityError), transaction.atomic():
        OrderLine.objects.create(order=order, copy_id=copy["id"], book_id=shop["waves"], sku=copy["sku"], title="The Waves", price_cents=800)


def test_a_held_copy_cannot_be_sold_elsewhere(shop):
    from bookstore.inventory.models import Copy

    (copy,) = inventory.receive(shop["waves"], price_cents=800)
    order = Order.objects.create(channel="web", number="W-test")
    Copy.objects.filter(id=copy["id"]).update(status="reserved", hold_order=order)
    with pytest.raises(SalesError):
        inventory.sell(copy["sku"])
    with pytest.raises(InventoryError):
        inventory.release(copy["sku"])
    with pytest.raises(InventoryError):
        inventory.withdraw(copy["sku"], "lost")


def test_sale_needs_a_price(shop):
    (copy,) = inventory.receive(shop["waves"])
    with pytest.raises(SalesError):
        inventory.sell(copy["sku"])
    assert inventory.sell(copy["sku"], price_cents=300)["status"] == "sold"


def test_buyer_facing_details(shop):
    (copy,) = inventory.receive(shop["waves"], price_cents=4500, condition_notes="Jacket price-clipped", jacket_condition="good", first_edition=True)
    assert copy["first_edition"] and copy["jacket_condition"] == "good" and copy["condition_notes"] == "Jacket price-clipped"
    copy = inventory.describe(copy["sku"], signed=True, weight_grams=450)
    assert copy["signed"] and copy["weight_grams"] == 450
    with pytest.raises(InventoryError):
        inventory.describe(copy["sku"], weight_grams=0)
    with pytest.raises(InventoryError):
        inventory.describe(copy["sku"], price_cents=1)


def test_locations_collections_and_shelving(shop):
    inventory.receive(shop["emma"], location="Fiction/British/A-F")
    inventory.receive(shop["waves"])
    inventory.receive(shop["eliot"])
    tree = {loc["path"]: loc["in_stock"] for loc in inventory.locations()}
    assert tree == {"Fiction": 1, "Fiction/British": 1, "Fiction/British/A-F": 1}
    plan = organize.shelving_plan()
    assert {(p["title"], p["to"]) for p in plan} == {("The Waves", "Fiction"), ("Selected Essays", "History")}
    assert organize.apply_plan(plan) == 2 and organize.shelving_plan() == []
    organize.create_collection("Bloomsbury", "The group and its circle")
    coll = organize.add_to_collection("Bloomsbury", shop["waves"], shop["eliot"])
    assert [b["title"] for b in coll["books"]] == ["Selected Essays", "The Waves"]
    assert organize.remove_from_collection("Bloomsbury", shop["eliot"])["books"][0]["title"] == "The Waves"
    assert inventory.ensure_location("fiction/british") == inventory.ensure_location("Fiction/British")   # case-insensitive


def test_tags(shop):
    assert organize.tag(shop["waves"], "Signed", "first edition", "signed") == ["first edition", "signed"]
    assert organize.untag(shop["waves"], "SIGNED") == ["first edition"]
    assert organize.all_tags() == [{"tag": "first edition", "books": 1}]


def test_duplicates_and_merge(shop):
    twin = catalog.add_book(title="Emma", authors=["Jane Austen"], description="The work, from a card")
    inventory.receive(twin, price_cents=300)
    organize.tag(twin, "card")
    groups = catalog.duplicates()
    assert [sorted(b["id"] for b in g) for g in groups] == [sorted([shop["emma"], twin])]
    merged = catalog.merge_books(shop["emma"], twin)
    assert merged["stock"]["in_stock"] == 1 and merged["tags"] == ["card"] and merged["description"] == "The work, from a card"
    assert catalog.get_book(twin) is None and catalog.duplicates() == []
