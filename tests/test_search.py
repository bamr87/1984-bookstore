"""Search and browse: the catalog matched by words and prefixes (typos forgiven), filtered, sorted and
grouped, with facets counted among the books the filters leave; and the same over the API."""

from __future__ import annotations

import pytest

from bookstore.catalog import organize, search
from bookstore.catalog import services as catalog
from bookstore.catalog.services import CatalogError
from bookstore.inventory import services as inventory

from .fixtures_search import *  # noqa: F403
from .fixtures_search import listed, rarity, titles, value


# -- words, prefixes and typos ---------------------------------------------------------------------
def test_search_prefixes_and_typos(shop):
    inventory.receive(shop["emma"], price_cents=450, location="Fiction/British")
    organize.tag(shop["waves"], "Signed", "first edition")
    assert [i["title"] for i in search.search("austen")["items"]] == ["Emma"]
    assert search.search("author:woolf")["items"][0]["title"] == "The Waves"
    assert search.search("tag:signed")["total"] == 1
    assert search.search("0141439580")["items"][0]["id"] == shop["emma"]
    assert search.search("in:Fiction")["items"][0]["locations"] == ["Fiction/British"]
    assert search.search("year:1930-1935")["total"] == 2
    assert search.search("status:in_stock")["total"] == 1
    assert search.search('subject:"love stories"')["total"] == 1
    fuzzy = search.search("Virgina Wolf Waves")
    assert fuzzy["fuzzy"] and fuzzy["items"][0]["title"] == "The Waves"
    assert search.search('emma"')["total"] == 1                 # the query language's syntax in the box is inert…
    assert search.search('emma" OR ) NEAR(')["total"] == 0      # …"or" and "near" are just words
    assert search.search("emma & !austen | (<->)")["total"] == 1
    assert search.search("")["total"] == 3


def test_words_match_as_prefixes_and_without_accents(shop):
    catalog.add_book(title="Enten – Eller", authors=["Søren Kierkegaard"], published_year=1843)
    assert titles(search.search("kierkegaard")) == ["Enten – Eller"]
    assert titles(search.search("SØREN")) == ["Enten – Eller"]          # "ø" is read as "o", as the index reads it
    assert titles(search.search("virg wav")) == ["The Waves"]           # every word, as a prefix
    assert titles(search.search("author:Søren")) == ["Enten – Eller"]
    assert search.search("hogarth")["total"] == 1 and search.search("publisher:hogarth")["total"] == 1
    assert search.search("publisher:penguin")["total"] == 0
    assert search.search("author:fiction")["total"] == 0                # a prefix searches its own part of the book
    assert search.search("!!!")["total"] == 0


def test_relevance_puts_the_title_first(shop):
    essays = catalog.add_book(title="Essays on Emma", authors=["A. Critic"], description="Austen's Emma, and the waves of criticism")
    ranked = search.search("waves")
    assert ranked["sort"] == "relevance" and titles(ranked) == ["The Waves", "Essays on Emma"]
    assert search.search("waves")["items"][1]["id"] == essays


def test_parse_reads_prefixes_and_keywords_win():
    query = search.parse('austen author:"jane austen" in:Fiction/British year:1800-1820 value:5- rarity:rare status:in_stock tag:brit',
                         tag="classic", value_from=0)
    assert (query.text, query.author, query.location, query.tag) == ("austen", "jane austen", "Fiction/British", "classic")
    assert (query.year_from, query.year_to, query.value_from, query.value_to) == (1800, 1820, 0, None)
    assert (query.rarity, query.in_stock) == ("rare", True)
    assert search.parse("value:-20").value_to == 2000 and search.parse("value:5.50-20").value_from == 550
    assert search.parse("9780141439587").isbn == "9780141439587" and search.parse('unbalanced "quote').text == 'unbalanced "quote'


def test_summary(shop):
    inventory.receive(shop["waves"], quantity=2, price_cents=800, location="Fiction/Modern")
    inventory.receive(shop["waves"], price_cents=650, location="Front Table")
    organize.tag(shop["waves"], "signed")
    value(shop["waves"], 1500, base_cents=1984)
    rarity(shop["waves"], 55, "scarce")
    item = search.summary(shop["waves"])
    assert (item["in_stock"], item["price_from"], item["locations"], item["tags"]) == (3, 650, ["Fiction/Modern", "Front Table"], ["signed"])
    assert (item["value_cents"], item["base_cents"], item["total_cents"], item["rarity"], item["rarity_score"]) == (1500, 1984, 3484, "scarce", 55)
    assert item["authors"] == ["Virginia Woolf"] and item["verified"] is False and item["cards"] == 0 and item["edition_isbn"] is None
    assert [i["id"] for i in search.summaries([shop["eliot"], 999999, shop["emma"]])] == [shop["eliot"], shop["emma"]]
    with pytest.raises(CatalogError, match="no book"):
        search.summary(999999)


def test_an_inventory_cards_probable_edition_is_found_by_its_isbn(shop):
    from bookstore.catalog.models import BookEdition
    from bookstore.intake.models import Scan

    BookEdition.objects.create(book_id=shop["eliot"], edition_key="OL1M", rank=1, score=0.9, probable=True, isbn13="9780156806541")
    BookEdition.objects.create(book_id=shop["eliot"], edition_key="OL2M", rank=2, score=0.4, isbn13="9780571086245")
    Scan.objects.create(source="card", parsed={"title": "Selected Essays"}, status="accepted", book_id=shop["eliot"])
    assert titles(search.search("9780156806541")) == ["Selected Essays"] and titles(search.search("isbn:0156806541")) == ["Selected Essays"]
    assert search.search("9780571086245")["total"] == 1   # any edition its evidence points to
    item = search.summary(shop["eliot"])
    assert (item["isbn13"], item["edition_isbn"], item["cards"]) == (None, "9780156806541", 1)


# -- browse: the whole catalog ---------------------------------------------------------------------
def test_every_book_sorted_with_the_missing_last_either_way(shelf):
    assert titles(listed()) == ["The Atlas", "Beowulf", "Emma", "Good Omens", "Persuasion"]   # by title, "The" set aside
    assert titles(listed(sort="year")) == ["Emma", "Persuasion", "The Atlas", "Good Omens", "Beowulf"]
    assert titles(listed(sort="year", order="desc")) == ["Good Omens", "The Atlas", "Persuasion", "Emma", "Beowulf"]
    by_value = listed(sort="value")   # most valuable first by default; a value from similar books is none
    assert (by_value["order"], titles(by_value)[:3]) == ("desc", ["Persuasion", "Good Omens", "Emma"])
    assert titles(listed(sort="author"))[:3] == ["Emma", "Persuasion", "The Atlas"]   # Austen, Austen, Cartographer
    assert listed("austen")["sort"] == "relevance" and listed("austen", sort="title")["sort"] == "title"
    assert titles(listed(sort="publisher")) == ["Beowulf", "Good Omens", "Emma", "Persuasion", "The Atlas"]
    rarity(shelf["omens"], 70, "rare")
    assert titles(listed(sort="rarity"))[0] == "Good Omens"


def test_filters_for_binding_cover_and_market_price(shelf):
    assert titles(listed(binding="unknown")) == ["The Atlas"]
    assert titles(listed(binding="hardcover")) == ["Persuasion"]
    assert titles(listed(cover=True)) == ["Emma"]
    assert len(listed(cover=False)["items"]) == 4
    assert titles(listed(priced=True)) == ["Emma", "Good Omens", "Persuasion"]
    assert titles(listed(priced=False)) == ["The Atlas", "Beowulf"]
    assert titles(listed(value_from=1000)) == ["Persuasion", "Good Omens"]   # a value filter sorts by value
    assert titles(listed("value:5-10")) == ["Emma"]
    assert listed(cover=False)["query"] == {"cover": False}   # a False filter is still a filter
    rarity(shelf["omens"], 70, "rare")
    rarity(shelf["atlas"], 40, "scarce")
    assert titles(listed(rarity="rare")) == ["Good Omens"] and titles(listed("rarity:scarce")) == ["The Atlas", "Good Omens"]


def test_groups_list_a_book_under_each_author_and_section(shelf):
    by_author = listed(group="author")
    assert (by_author["total"], by_author["books"]) == (6, 5)   # Good Omens twice
    assert [(g["label"], g["books"]) for g in by_author["groups"]] == [
        ("Jane Austen", 2), ("A. Cartographer", 1), ("Neil Gaiman", 1), ("Terry Pratchett", 1), ("No author", 1)]
    assert [(i["group_label"], i["title"]) for i in by_author["items"]][:2] == [("Jane Austen", "Emma"), ("Jane Austen", "Persuasion")]
    by_section = listed(group="section")
    assert [(g["value"], g["books"]) for g in by_section["groups"]] == [("brit", 2), ("classic", 1), ("fantasy", 1), (None, 2)]
    assert by_section["items"][-1]["group_label"] == "No section"
    decades = listed(group="decade", sort="year", order="desc")   # groups follow the sort they share a field with
    assert [g["label"] for g in decades["groups"]] == ["1990s", "1970s", "1810s", "Undated"]
    bands = listed(group="value")
    assert [(g["label"], g["books"]) for g in bands["groups"]] == [("$5–10", 1), ("$10–20", 1), ("$20–50", 1), ("Not priced by the market", 2)]
    assert listed(group="author", offset=2)["groups"] is None   # counts come with the first page only
    assert [i["group"] for i in listed(group="letter")["items"]] == ["A", "B", "E", "G", "P"]
    assert [g["label"] for g in listed(group="publisher")["groups"]] == ["Faber", "Gollancz", "Penguin", "No publisher"]
    assert [g["label"] for g in listed(group="binding")["groups"]] == ["hardcover", "paperback", "Binding unknown"]
    rarity(shelf["omens"], 70, "rare")
    assert [g["label"] for g in listed(group="rarity")["groups"]] == ["Rare", "No sign of rarity"]


def test_facets_count_within_the_filters(shelf):
    everything = search.facets()
    assert everything["show"] == {"books": 5, "in_stock": 0, "with_cover": 1, "without_cover": 4, "priced": 3, "unpriced": 2,
                                  "rare": 0, "scarce": 0}
    assert {b["value"]: b["books"] for b in everything["bindings"]} == {"paperback": 3, "hardcover": 1, "unknown": 1}
    assert [(v["label"], v["value_from"], v["value_to"]) for v in everything["values"]] == [
        ("$5–10", 500, 999), ("$10–20", 1000, 1999), ("$20–50", 2000, 4999)]
    brit = search.facets(search.parse("", tag="brit"))
    assert brit["show"]["books"] == 2 and [d["value"] for d in brit["decades"]] == [1810]
    assert {s["value"]: s["books"] for s in brit["sections"]} == {"brit": 2, "classic": 1}
    assert [a["value"] for a in brit["authors"]] == ["Jane Austen"]
    assert brit["publishers"] == [{"value": "Penguin", "books": 2}] and brit["subjects"] == [{"value": "Courtship", "books": 2}]
    organize.create_collection("Staff picks")
    organize.add_to_collection("Staff picks", shelf["omens"])
    assert search.facets()["collections"] == [{"value": "Staff picks", "books": 1}]
    assert search.facets(search.parse("austen"))["collections"] == [{"value": "Staff picks", "books": 0}]


def test_a_typo_still_honours_the_other_filters(shelf):
    assert titles(listed("Persuasoin")) == ["Persuasion"] and listed("Persuasoin")["fuzzy"]
    assert listed("Persuasoin", binding="paperback")["total"] == 0   # Persuasion is a hardcover


# -- the API ---------------------------------------------------------------------------------------
def test_the_api_lists_sorts_groups_and_counts(api, shelf):
    page = api.get("/api/v1/search", {"group": "author", "limit": 4}).json()
    assert (page["total"], page["books"], page["next_cursor"], len(page["groups"])) == (6, 5, "4", 5)
    rest = api.get("/api/v1/search", {"group": "author", "limit": 4, "cursor": page["next_cursor"]}).json()
    assert rest["groups"] is None and [i["group_label"] for i in rest["items"]] == ["Terry Pratchett", "No author"]
    item = page["items"][0]
    assert item["id"] == str(shelf["emma"]) and (item["binding"], item["tags"]) == ("paperback", ["brit"])
    filtered = api.get("/api/v1/search", {"binding": "paperback", "priced": "true", "sort": "value", "order": "asc"}).json()
    assert [i["title"] for i in filtered["items"]] == ["Emma", "Good Omens"]
    assert api.get("/api/v1/search", {"sort": "price"}).status_code == 422
    bad = api.get("/api/v1/search", {"binding": "vellum"}).json()["error"]
    assert bad["code"] == "request.invalid" and bad["details"][0]["field"] == "binding"
    assert api.get("/api/v1/search", {"cursor": "abc"}).json()["error"]["code"] == "request.bad_cursor"
    assert api.get("/api/v1/search", {"limit": 101}).status_code == 422
    facets = api.get("/api/v1/browse", {"q": "austen", "year_from": 1816}).json()
    assert facets["show"]["books"] == 1 and facets["bindings"] == [{"value": "hardcover", "books": 1}]
    assert api.get("/api/v1/browse").json()["show"]["books"] == 5   # no filters: the whole catalog, as before
    assert api.get("/api/v1/browse", {"cover": "false"}).json()["show"]["books"] == 4
    assert len(api.get("/api/v1/browse", {"limit": 1}).json()["sections"]) == 1


def test_search_pages_by_an_opaque_cursor(api):
    for n in range(5):
        catalog.add_book(title=f"Volume {n}", authors=["A. Writer"])
    hits = api.get("/api/v1/search?q=volume&limit=3").json()
    assert hits["total"] == 5 and len(hits["items"]) == 3 and hits["next_cursor"] == "3"
    rest = api.get("/api/v1/search?q=volume&limit=3&cursor=3").json()
    assert len(rest["items"]) == 2 and rest["next_cursor"] is None
    fuzzy = api.get("/api/v1/search?q=volme").json()
    assert fuzzy["fuzzy"] and fuzzy["total"] == 5 and fuzzy["next_cursor"] is None


def test_search_needs_a_staff_account(anon):
    assert anon.get("/api/v1/search").status_code == 401 and anon.get("/api/v1/browse").status_code == 401
