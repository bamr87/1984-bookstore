"""Signs of rarity: no copy on offer, a seller's asking price, a high value, few editions, an old
printing, a dear card price; a score, a level and a reason for each sign."""

# ruff: noqa: F811 - the fixtures imported from fixtures_market are named again by the tests that use them
from __future__ import annotations

import pytest

from bookstore.catalog import services as catalog
from bookstore.market import rarity
from bookstore.market import services as market

from .fixtures_market import card, edition, needs, route, search_port  # noqa: F401

pytestmark = pytest.mark.usefixtures("search_port")


def carded(title: str, isbn: str, *, editions: int, list_cents: int, **quote) -> int:
    book = catalog.add_book(title=title, authors=["A. Writer"], binding="hardcover")
    catalog.update_book(book, edition_count=editions)
    card(book, title=title, list_price_cents=list_cents)
    edition(book, isbn, probable=True)
    market.store(market.Quote(source="betterworldbooks", isbn13=isbn, found=True, **quote))
    return book


@pytest.fixture
def rare_shop() -> dict[str, int]:
    books = {
        "monster": carded("The Hawkline Monster", "9780671218096", editions=1, list_cents=2500, market_cents=33749),   # nobody offers one
        "common": carded("Watership Down", "9780380002931", editions=300, list_cents=225, used_cents=596, used_offers=156),
        "scarce": carded("Las Monjas", "9780806108605", editions=3, list_cents=1200, used_cents=4473, used_offers=1),
        # a common book whose other, out-of-print edition carries a seller's $793.13: that price is not this copy's
        "fellowship": carded("The Fellowship of the Ring", "9780345272584", editions=40, list_cents=295, used_cents=706, used_offers=1),
    }
    edition(books["fellowship"], "9780345248275", rank=1)
    market.store(market.Quote(source="betterworldbooks", isbn13="9780345248275", found=True, market_cents=79313))
    return books


def test_rare_and_scarce_books_and_why(rare_shop):
    valued = market.value_books()
    assert valued["rarity"] == {"rare": 1, "scarce": 1}
    fellowship = rarity.rarity_of(rare_shop["fellowship"])
    assert fellowship["asking_cents"] is None and fellowship["level"] is None

    rare = rarity.rarity_of(rare_shop["monster"])
    assert (rare["level"], rare["score"], rare["asking_cents"]) == ("rare", 75, 33749)
    assert [s["code"] for s in rare["signals"]] == ["no_copy", "asking", "one_edition", "dear"]
    assert "a seller asks $337.49 where nobody offers a copy" in [s["text"] for s in rare["signals"]]
    assert rarity.rarity_of(rare_shop["common"]) is None                      # 156 copies on offer, 300 editions: nothing rare about it
    middling = rarity.rarity_of(rare_shop["scarce"])
    assert (middling["level"], middling["score"]) == ("scarce", 35) and [s["code"] for s in middling["signals"]] == ["one_copy", "value", "few_editions"]
    assert [b["title"] for b in rarity.rarest()] == ["The Hawkline Monster", "Las Monjas"]
    assert [b["title"] for b in rarity.rarest(level="scarce")] == ["Las Monjas"]
    top = rarity.rarest(limit=1)[0]
    assert top["authors"] == ["A. Writer"] and top["basis"] == "similar"
    assert top["value_cents"] == market.value_of(rare_shop["monster"])["value_cents"] == 706   # the median of the three priced books


def test_an_old_printing_counts_and_the_scores_are_rebuilt(rare_shop):
    book = catalog.add_book(title="An Old Book", authors=["A. Writer"])
    edition(book, "9780000000011", probable=True, year=1948)
    market.value_books()
    old = rarity.rarity_of(book)
    assert [s["code"] for s in old["signals"]] == ["old"] and old["level"] is None
    market.store(market.Quote(source="betterworldbooks", isbn13="9780000000011", found=False))
    market.value_books()
    assert [s["code"] for s in rarity.rarity_of(book)["signals"]] == ["unknown", "old"]   # asked, and nobody lists it


def test_the_api_shows_the_signs(api, rare_shop):
    market.value_books()
    monster = rare_shop["monster"]
    book = api.get(f"/api/v1/books/{monster}").json()
    assert book["rarity"]["level"] == "rare" and len(book["rarity"]["signals"]) == 4
    summary = api.get("/api/v1/market").json()
    assert summary["rarity"] == {"rare": 1, "scarce": 1} and summary["rare"][0]["title"] == "The Hawkline Monster"
    assert summary["rare"][0]["book_id"] == str(monster)
    assert api.get(f"/api/v1/books/{monster}/market").json()["rarity"]["score"] == 75


@needs("bookstore.catalog.search", "parse", "facets")
def test_search_filters_sorts_and_groups_by_rarity(rare_shop):
    from bookstore.catalog import search

    market.value_books()

    def titles(**options):
        query = search.parse("", **{k: v for k, v in options.items() if k not in ("sort", "group")})
        query.sort, query.group = options.get("sort"), options.get("group")
        return [(i["title"], i.get("group_label")) for i in search.search(query)["items"]]

    assert titles(rarity="rare") == [("The Hawkline Monster", None)]
    assert titles(rarity="scarce", sort="rarity") == [("The Hawkline Monster", None), ("Las Monjas", None)]
    assert titles(group="rarity")[-1] == ("Watership Down", "No sign of rarity")
    assert search.facets()["show"]["rare"] == 1 and search.facets()["show"]["scarce"] == 2


@pytest.mark.skipif(not route("/api/v1/search"), reason="needs the search endpoint from the search port")
def test_the_search_api_filters_by_rarity(api, rare_shop):
    market.value_books()
    assert api.get("/api/v1/search", {"rarity": "rare"}).json()["books"] == 1
    assert api.get("/api/v1/search", {"rarity": "unheard-of"}).status_code == 422
