"""Browse: the whole catalog through the search API, filtered, sorted and grouped, with facets counted
among the books the filters leave."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from bookstore import catalog, organize, search
from bookstore.api import create_app


def value(conn, book_id: int, cents: int, basis: str = "edition") -> None:
    conn.execute(
        "INSERT INTO book_values (book_id, value_cents, low_cents, high_cents, currency, basis, confidence, points, offers, explanation, computed_at) "
        "VALUES (?, ?, ?, ?, 'USD', ?, 'medium', 1, 1, 'test', '2026-12-12T00:00:00Z')", (book_id, cents, cents, cents, basis))


@pytest.fixture
def shelf(conn):
    """Five books: two sections, a co-authored book, a book with no year, one with no binding, values
    from the market and one borrowed from similar books."""
    books = {
        "emma": catalog.add_book(conn, title="Emma", authors=["Jane Austen"], publisher="Penguin", published_year=1815,
                                 binding="paperback", cover_url="https://covers.openlibrary.org/b/id/1-M.jpg", subjects=["Courtship"]),
        "persuasion": catalog.add_book(conn, title="Persuasion", authors=["Jane Austen"], publisher="Penguin", published_year=1817,
                                       binding="hardcover", subjects=["Courtship"]),
        "omens": catalog.add_book(conn, title="Good Omens", authors=["Terry Pratchett", "Neil Gaiman"], publisher="Gollancz",
                                  published_year=1990, binding="paperback"),
        "beowulf": catalog.add_book(conn, title="Beowulf", publisher="Faber", binding="paperback"),
        "atlas": catalog.add_book(conn, title="The Atlas", authors=["A. Cartographer"], published_year=1972),
    }
    organize.tag(conn, books["emma"], "brit")
    organize.tag(conn, books["persuasion"], "brit", "classic")
    organize.tag(conn, books["omens"], "fantasy")
    value(conn, books["emma"], 650)
    value(conn, books["persuasion"], 2400)
    value(conn, books["omens"], 1200, basis="work")
    value(conn, books["beowulf"], 700, basis="similar")   # a placeholder, not a market value
    return books


def listed(conn, text: str = "", **options) -> dict:
    query = search.parse(text, **{k: v for k, v in options.items() if k not in ("sort", "order", "group", "limit", "offset")})
    for key in ("sort", "order", "group", "limit", "offset"):
        if key in options:
            setattr(query, key, options[key])
    return search.search(conn, query)


def titles(result: dict) -> list[str]:
    return [i["title"] for i in result["items"]]


def test_every_book_sorted_with_the_missing_last_either_way(conn, shelf):
    assert titles(listed(conn)) == ["The Atlas", "Beowulf", "Emma", "Good Omens", "Persuasion"]   # by title, "The" set aside
    assert titles(listed(conn, sort="year")) == ["Emma", "Persuasion", "The Atlas", "Good Omens", "Beowulf"]
    assert titles(listed(conn, sort="year", order="desc")) == ["Good Omens", "The Atlas", "Persuasion", "Emma", "Beowulf"]
    by_value = listed(conn, sort="value")   # most valuable first by default; a value from similar books is none
    assert (by_value["order"], titles(by_value)[:3]) == ("desc", ["Persuasion", "Good Omens", "Emma"])
    assert titles(listed(conn, sort="author"))[:3] == ["Emma", "Persuasion", "The Atlas"]   # Austen, Austen, Cartographer
    assert listed(conn, "austen")["sort"] == "relevance" and listed(conn, "austen", sort="title")["sort"] == "title"


def test_filters_for_binding_cover_and_market_price(conn, shelf):
    assert titles(listed(conn, binding="unknown")) == ["The Atlas"]
    assert titles(listed(conn, binding="hardcover")) == ["Persuasion"]
    assert titles(listed(conn, cover=True)) == ["Emma"]
    assert len(listed(conn, cover=False)["items"]) == 4
    assert titles(listed(conn, priced=True)) == ["Emma", "Good Omens", "Persuasion"]
    assert titles(listed(conn, priced=False)) == ["The Atlas", "Beowulf"]
    assert titles(listed(conn, value_from=1000)) == ["Persuasion", "Good Omens"]   # a value filter sorts by value
    assert listed(conn, cover=False)["query"] == {"cover": False}   # a False filter is still a filter


def test_groups_list_a_book_under_each_author_and_section(conn, shelf):
    by_author = listed(conn, group="author")
    assert (by_author["total"], by_author["books"]) == (6, 5)   # Good Omens twice
    assert [(g["label"], g["books"]) for g in by_author["groups"]] == [
        ("Jane Austen", 2), ("A. Cartographer", 1), ("Neil Gaiman", 1), ("Terry Pratchett", 1), ("No author", 1)]
    assert [(i["group_label"], i["title"]) for i in by_author["items"]][:2] == [("Jane Austen", "Emma"), ("Jane Austen", "Persuasion")]
    by_section = listed(conn, group="section")
    assert [(g["value"], g["books"]) for g in by_section["groups"]] == [("brit", 2), ("classic", 1), ("fantasy", 1), (None, 2)]
    assert by_section["items"][-1]["group_label"] == "No section"
    decades = listed(conn, group="decade", sort="year", order="desc")   # groups follow the sort they share a field with
    assert [g["label"] for g in decades["groups"]] == ["1990s", "1970s", "1810s", "Undated"]
    bands = listed(conn, group="value")
    assert [(g["label"], g["books"]) for g in bands["groups"]] == [("$5–10", 1), ("$10–20", 1), ("$20–50", 1), ("Not priced by the market", 2)]
    assert listed(conn, group="author", offset=2)["groups"] is None   # counts come with the first page only
    assert [i["group"] for i in listed(conn, group="letter")["items"]] == ["A", "B", "E", "G", "P"]


def test_facets_count_within_the_filters(conn, shelf):
    everything = search.facets(conn)
    assert everything["show"] == {"books": 5, "in_stock": 0, "with_cover": 1, "without_cover": 4, "priced": 3, "unpriced": 2,
                                  "rare": 0, "scarce": 0}
    assert {b["value"]: b["books"] for b in everything["bindings"]} == {"paperback": 3, "hardcover": 1, "unknown": 1}
    assert [(v["label"], v["value_from"], v["value_to"]) for v in everything["values"]] == [
        ("$5–10", 500, 999), ("$10–20", 1000, 1999), ("$20–50", 2000, 4999)]
    brit = search.facets(conn, search.parse("", tag="brit"))
    assert brit["show"]["books"] == 2 and [d["value"] for d in brit["decades"]] == [1810]
    assert {s["value"]: s["books"] for s in brit["sections"]} == {"brit": 2, "classic": 1}
    assert [a["value"] for a in brit["authors"]] == ["Jane Austen"]


@pytest.fixture
def client(conn, settings, lookup, shelf):
    with TestClient(create_app(settings, conn=conn, lookup=lookup)) as test_client:
        yield test_client


def test_the_api_lists_sorts_groups_and_counts(client, shelf):
    page = client.get("/api/v1/search", params={"group": "author", "limit": 4}).json()
    assert (page["total"], page["books"], page["next_cursor"], len(page["groups"])) == (6, 5, "4", 5)
    rest = client.get("/api/v1/search", params={"group": "author", "limit": 4, "cursor": page["next_cursor"]}).json()
    assert rest["groups"] is None and [i["group_label"] for i in rest["items"]] == ["Terry Pratchett", "No author"]
    item = page["items"][0]
    assert item["id"] == str(shelf["emma"]) and (item["binding"], item["tags"]) == ("paperback", ["brit"])
    filtered = client.get("/api/v1/search", params={"binding": "paperback", "priced": "true", "sort": "value", "order": "asc"}).json()
    assert [i["title"] for i in filtered["items"]] == ["Emma", "Good Omens"]
    assert client.get("/api/v1/search", params={"sort": "price"}).status_code == 422
    assert client.get("/api/v1/search", params={"binding": "vellum"}).status_code == 422
    facets = client.get("/api/v1/browse", params={"q": "austen", "year_from": 1816}).json()
    assert facets["show"]["books"] == 1 and facets["bindings"] == [{"value": "hardcover", "books": 1}]
    assert client.get("/api/v1/browse").json()["show"]["books"] == 5   # no filters: the whole catalog, as before
