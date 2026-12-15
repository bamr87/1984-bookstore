"""The open market: prices by ISBN from Better World Books (through Open Library) and eBay, kept as
history, and each book's estimated retail value with its basis and confidence."""

# ruff: noqa: F811 - the fixtures imported from fixtures_market are named again by the tests that use them
from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

from bookstore.catalog import services as catalog
from bookstore.conf import load_settings
from bookstore.core.models import AuditEvent
from bookstore.inventory import services as inventory
from bookstore.market import services as market
from bookstore.market.models import MarketIsbn, MarketQuote
from bookstore.mcp.tools import Tools

from .fixtures_market import card, edition, editions_port, market_on, needs, needs_command, route, run, search_port  # noqa: F401

pytestmark = pytest.mark.usefixtures("search_port")

PROBABLE = "9780345272584"   # the edition a card points to
OTHER = "9780345253439"      # another ranked edition
BOT = "9780345248275"        # an out-of-print ISBN a seller's software prices at hundreds of dollars
PRICEY = "9780395489321"
TOWERS = "9780345272591"

# Open Library's /prices.json answer for the probable Fellowship edition, as it came back on 2026-12-11
REAL = {"amazon": {}, "betterworldbooks": {
    "url": "http://www.anrdoezrs.net/links/8196539/type/dlg/http://www.betterworldbooks.com/-id-9780345272584",
    "isbn": "9780345272584", "market_price": "$6.98", "price": "$7.06 (used)", "price_amt": "7.06", "qlt": "used",
    "new_price": "0.00", "new_qty": 0, "used_price": "7.06", "used_qty": 1}, "key": "/books/OL26449840M"}


@dataclass
class Ed:
    isbn13: str | None
    language: str | None
    year: int | None


@pytest.fixture
def shop():
    """Five books: one with a probable edition, one priced only through another edition, one whose probable
    edition has only a market price, one whose other editions have only market prices, and one the market
    knows nothing about."""
    books = {
        "lotr": catalog.add_book(title="The Fellowship of the Ring", authors=["J.R.R. Tolkien"], binding="paperback"),
        "rare": catalog.add_book(title="Master of Middle-earth", authors=["Paul Kocher"], binding="paperback"),
        "towers": catalog.add_book(title="The Two Towers", authors=["J.R.R. Tolkien"], binding="paperback"),
        "dune": catalog.add_book(title="Dune", authors=["Frank Herbert"], binding="hardcover"),
        "hobbit": catalog.add_book(title="The Hobbit", authors=["J.R.R. Tolkien"], binding="hardcover"),
    }
    edition(books["lotr"], PROBABLE, probable=True)
    edition(books["lotr"], OTHER, rank=1)
    edition(books["lotr"], BOT, rank=2)
    edition(books["rare"], BOT)
    edition(books["rare"], PRICEY, rank=1)
    edition(books["towers"], TOWERS)
    edition(books["hobbit"], PRICEY, probable=True)
    return books


@pytest.fixture
def offers(web):
    web.offer(PROBABLE, used="7.06", used_qty=1, market="6.98")
    web.offer(OTHER, used="5.96", used_qty=156, market="6.39")
    web.offer(BOT, market="793.13")
    web.offer(PRICEY, market="42.71")
    web.offer(TOWERS, used="4.50", used_qty=3)
    return web


def test_open_librarys_price_lookup_reads_as_a_quote():
    quote = market.parse_betterworldbooks(PROBABLE, REAL)
    assert (quote.found, quote.used_cents, quote.used_offers, quote.new_cents, quote.market_cents) == (True, 706, 1, None, 698)
    assert quote.url == "https://www.betterworldbooks.com/-id-9780345272584"   # the shop, not the affiliate redirect
    nothing = market.parse_betterworldbooks("9780000000002", {"amazon": {}, "betterworldbooks": {
        "market_price": None, "price": None, "new_price": None, "new_qty": None, "used_price": None, "used_qty": None}})
    assert not nothing.found and nothing.used_cents is None and nothing.market_cents is None


def test_collect_asks_each_isbn_once_and_values_each_book_from_its_closest_prices(shop_settings, http, shop, offers):
    source = market.Market(shop_settings, client=http)
    result = market.collect(source)
    assert (result["asked"], result["found"], result["valued"]) == (5, 5, 5)   # BOT and PRICEY belong to two books: asked once
    assert result["by_basis"] == {"edition": 1, "work": 1, "similar": 3}

    lotr = market.value_of(shop["lotr"])
    assert (lotr["value_cents"], lotr["basis"], lotr["confidence"]) == (706, "edition", "medium")
    assert "probable edition (not confirmed), ISBN 9780345272584: Better World Books $7.06 (1 copy)" in lotr["explanation"]
    towers = market.value_of(shop["towers"])
    assert (towers["value_cents"], towers["basis"], towers["confidence"]) == (450, "work", "medium")
    # a market price with no copy on offer sets no value, not even the book's own edition's: it is named and left out ...
    hobbit = market.value_of(shop["hobbit"])
    assert (hobbit["value_cents"], hobbit["basis"], hobbit["confidence"]) == (578, "similar", "low")
    assert "The market price given for its edition (Better World Books $42.71) is left out" in hobbit["explanation"]
    assert [p["cents"] for p in hobbit["detail"]["set_aside"]] == [4271]
    # ... and another edition's, like the $793 a repricing program asks for an out-of-print ISBN, is not even named
    rare = market.value_of(shop["rare"])
    assert (rare["value_cents"], rare["basis"]) == (578, "similar") and "left out" not in rare["explanation"]
    dune = market.value_of(shop["dune"])
    assert (dune["value_cents"], dune["basis"], dune["confidence"]) == (578, "similar", "low")
    assert dune["explanation"].startswith("No used copy on offer for this book or its editions: the median market value of the 2 books")
    assert [b["title"] for b in market.summary()["top"]] == ["The Fellowship of the Ring", "The Two Towers"]   # no low confidence
    assert MarketIsbn.objects.filter(book_id=shop["lotr"]).count() == 3

    calls = len(offers.calls)
    again = market.collect(source)
    assert (again["asked"], again["fresh"]) == (0, 5) and len(offers.calls) == calls   # nothing is asked twice within a month

    offers.offer(PROBABLE, used="9.00", used_qty=4)
    market.collect(source, book_ids=[shop["lotr"]], refresh=True)
    assert MarketQuote.objects.filter(isbn13=PROBABLE).count() == 2   # history
    lotr = market.value_of(shop["lotr"])
    assert (lotr["value_cents"], lotr["confidence"]) == (900, "high")
    detail = market.book_market(shop["lotr"])
    assert [(q["isbn13"], q["relation"]) for q in detail["quotes"]] == [(PROBABLE, "probable"), (BOT, "edition"), (OTHER, "edition")]
    assert detail["quotes"][0]["edition"]["publisher"] == "Ballantine Books"
    assert [h["used_cents"] for h in detail["history"] if h["isbn13"] == PROBABLE] == [900, 706]
    events = AuditEvent.objects.filter(kind="market.collected").order_by("id")
    assert events.count() == 3 and [e.book_id for e in events] == [None, None, shop["lotr"]]
    assert events.last().detail == {"sources": ["betterworldbooks"], "asked": 3, "found": 3, "valued": 5}

    with pytest.raises(market.MarketError, match="no book 999999"):
        market.collect(source, book_ids=[999999])


def test_a_book_without_isbn_editions_is_priced_through_other_editions_of_its_work(shop_settings, http, web, editions_port):
    class Mirror:
        def editions(self, work_key):
            assert work_key == "openlibrary:/works/OL1W"
            return [Ed(None, "eng", 1950), Ed("9780000000011", "fre", 2001), Ed("9780000000028", "eng", 1980), Ed("9780000000035", "eng", 1999)]

    book = catalog.add_book(title="Old Book", authors=["A. Writer"], work_key="openlibrary:/works/OL1W")
    web.offer("9780000000035", used="3.00", used_qty=2)
    web.offer("9780000000028", used="45.00", used_qty=1)   # a scarce edition's asking price
    result = market.collect(market.Market(shop_settings, client=http), mirror=Mirror())
    assert result["asked"] == 2   # English first, newest first
    assert market.isbns_for(book) == [("9780000000035", "work"), ("9780000000028", "work")]   # kept: no mirror needed later
    value = market.value_of(book)
    # another edition is a substitute: a reader buys the cheapest, so the scarce one's price only widens the range
    assert (value["value_cents"], value["low_cents"], value["high_cents"]) == (300, 300, 4500)
    assert (value["basis"], value["confidence"]) == ("work", "medium")
    assert value["explanation"].endswith("$3.00 (2 copies), ISBN 9780000000035; Better World Books $45.00 (1 copy), "
                                         "ISBN 9780000000028. The value is the lowest of these.")


def test_ebay_listings_by_isbn_and_by_title(shop_settings, web, http):
    ebay = replace(shop_settings, market_sources=("ebay",), ebay_client_id="app", ebay_client_secret="secret")
    moby = catalog.add_book(title="Moby Dick", authors=["Herman Melville"], binding="paperback")
    edition(moby, PROBABLE, probable=True)
    ships = catalog.add_book(title="Sailing Ships", authors=["Björn Landström"], binding="hardcover")
    web.listing(PROBABLE, "12.00")
    web.listing(PROBABLE, "8.00", condition_id="5000")
    web.listing(PROBABLE, "30.00", condition_id="1000")
    title = catalog.get_book(ships)["title"]
    web.listing(f"{title} landstrom", "25.00", title="Sailing Ships by Bjorn Landstrom 1969 hardcover")
    web.listing(f"{title} landstrom", "5.00", title="Model ships in bottles, a guide (Landstrom)")
    source = market.Market(ebay, client=http)
    result = market.collect(source)
    assert (result["asked"], result["found"], web.tokens) == (2, 2, 1)   # one token serves the run

    value = market.value_of(moby)
    assert (value["value_cents"], value["basis"], value["confidence"]) == (1000, "edition", "medium")
    assert "eBay $10.00 (median of 2 listings)" in value["explanation"]
    quote = market.book_market(moby)["quotes"][0]
    assert (quote["used_offers"], quote["new_cents"], quote["listings"], quote["low_cents"], quote["high_cents"]) == (2, 3000, 3, 800, 3000)
    ships_value = market.value_of(ships)
    assert (ships_value["value_cents"], ships_value["basis"], ships_value["confidence"]) == (2500, "title", "low")   # the guide is not this book
    assert MarketQuote.objects.get(book_id=ships).raw["items"][0]["title"].startswith("Sailing Ships")

    no_keys = market.Market(replace(shop_settings, market_sources=("ebay",)))
    assert no_keys.sources == [] and "BOOKSTORE_EBAY_CLIENT_ID" in no_keys.unavailable()[0]
    assert market.Market(replace(shop_settings, offline=True)).sources == []


def test_a_refusing_source_is_left_alone_and_nothing_is_recorded(shop_settings, http, shop, offers):
    offers.fail_with = 429
    source = market.Market(shop_settings, client=http)
    result = market.collect(source)
    assert result["asked"] == 0 and len(offers.calls) == 1 and "skipped for the rest of this run" in result["errors"][0]
    assert MarketQuote.objects.count() == 0


def test_an_answer_with_a_nul_character_is_kept_without_it():
    book = catalog.add_book(title="Sailing Ships")
    market.store(market.Quote("ebay", book_id=book, query="sailing ships", found=True, used_cents=2500, used_offers=1,
                              raw={"items": [{"title": "Sailing\x00 Ships"}]}))
    assert MarketQuote.objects.get().raw == {"items": [{"title": "Sailing Ships"}]}


@needs("bookstore.catalog.search", "parse")
def test_search_filters_and_ranks_by_value():
    from bookstore.catalog import search

    for text, low, high in (("value:20", 2000, None), ("value:-5", None, 500), ("value:$5.50-20", 550, 2000), ("value:x", None, None)):
        q = search.parse(text)
        assert (q.value_from, q.value_to) == (low, high)


def test_api_market_value_refresh_and_summary(api, settings, market_on, shop, offers):
    book = shop["lotr"]
    assert api.get(f"/api/v1/books/{book}").json()["value"] is None
    assert api.get(f"/api/v1/books/{book}/market").json()["quotes"] == []
    refreshed = api.post(f"/api/v1/books/{book}/market")
    assert refreshed.status_code == 200, refreshed.content
    body = refreshed.json()
    assert body["asked"] == 3 and body["market"]["value"]["value_cents"] == 706 and body["market"]["value"]["book_id"] == str(book)
    assert body["market"]["quotes"][0]["fetched_at"].endswith("Z")
    value = api.get(f"/api/v1/books/{book}").json()["value"]
    assert value["basis"] == "edition" and "detail" not in value
    summary = api.get("/api/v1/market").json()
    assert summary["priced_by_market"] == 1 and summary["top"][0]["book_id"] == str(book)
    assert api.get("/api/v1/market", {"limit": "0"}).status_code == 422
    assert AuditEvent.objects.filter(kind="market.collected", book_id=book).get().actor.email == "clerk@example.com"
    assert api.get("/api/v1/books/999999/market").status_code == 404

    settings.SHOP = settings.SHOP.override(offline=True)
    refused = api.post(f"/api/v1/books/{book}/market")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "market.unavailable"


def test_the_market_api_is_staff_only(anon, shop):
    assert anon.get(f"/api/v1/books/{shop['lotr']}/market").status_code == 401
    assert anon.get("/api/v1/market").status_code == 401


@pytest.mark.skipif(not (route("/api/v1/search") and route("/api/v1/analytics/summary") and route("/api/v1/exports/books.csv")),
                    reason="needs the search, analytics and exports endpoints from other areas' ports")
def test_api_search_analytics_and_exports_carry_the_value(api, market_on, shop, offers):
    book = shop["lotr"]
    api.post(f"/api/v1/books/{book}/market")
    found = api.get("/api/v1/search", {"q": "value:5-10"}).json()
    assert [i["id"] for i in found["items"]] == [str(book)] and found["items"][0]["value_cents"] == 706
    everything = api.get("/api/v1/search", {"q": "value:1-"}).json()["items"]
    assert everything[0]["id"] == str(book)   # a value filter ranks by value
    assert api.get("/api/v1/analytics/summary").json()["market"]["priced_by_market"] == 1
    by = api.get("/api/v1/analytics/breakdown", {"by": "binding"}).json()
    assert any(row["value_cents"] for row in by["items"])
    exported = api.get("/api/v1/exports/books.csv").content.decode()
    assert "estimated_value,value_basis,value_confidence" in exported.splitlines()[0] and "7.06,edition,medium" in exported


def test_merging_books_keeps_their_title_search_prices():
    keep = catalog.add_book(title="Sailing Ships", authors=["Björn Landström"])
    drop = catalog.add_book(title="Sailing ships", authors=["Bjorn Landstrom"])
    market.store(market.Quote("ebay", book_id=drop, query="sailing ships landstrom", found=True, used_cents=2500, used_offers=1))
    catalog.merge_books(keep, drop)
    assert MarketQuote.objects.get().book_id == keep
    market.value_books()
    assert market.value_of(keep)["basis"] == "title"


@pytest.fixture
def priced_fellowship():
    book = catalog.add_book(title="The Fellowship of the Ring", authors=["J.R.R. Tolkien"], binding="paperback")
    edition(book, PROBABLE, probable=True)
    market.store(market.parse_betterworldbooks(PROBABLE, REAL))
    market.value_books(base_cents=1984)
    return book


def test_mcp_tools_give_values_and_the_prices_behind_them(shop_settings, priced_fellowship):
    tools = Tools(shop_settings)
    book = priced_fellowship
    found = tools.book_market_value(book)
    assert found["value"]["value_cents"] == 706 and found["quotes"][0]["source_name"] == "Better World Books"
    assert "detail" not in found["value"] and "id" not in found["quotes"][0]
    assert tools.market_summary(5)["top"][0]["title"] == "The Fellowship of the Ring"
    assert tools.shop_book(book)["value"]["basis"] == "edition"
    with pytest.raises(ValueError, match="no book"):
        tools.book_market_value(999999)
    assert "Valued: 1 books, 1 of them" in tools.about()


@needs("bookstore.catalog.search", "parse")
def test_mcp_shop_search_filters_by_value(shop_settings, priced_fellowship):
    assert Tools(shop_settings).shop_search("value:5-")["books"][0]["value_cents"] == 706


def test_cli_market_show_summary_value_rare_and_offline_collect(run, priced_fellowship):
    book = priced_fellowship
    code, shown = run("market", "show", str(book))
    assert code == 0, shown
    assert "$7.06" in shown and "probable" in shown and "Better World Books" in shown and "total     $26.90" in shown
    code, summary = run("market", "summary")
    assert "1 of 1 books" in summary and "Fellowship" in summary
    assert "valued 1 book(s): 1 edition" in run("market", "value")[1]
    code, as_json = run("market", "show", str(book), "--json")
    assert code == 0 and '"value_cents": 706' in as_json and '"fetched_at": "20' in as_json
    assert "nothing reads rare yet" in run("market", "rare")[1]
    assert run("market", "rare", "--level", "legendary")[0] == 1
    code, refused = run("market", "collect", "--offline")
    assert code == 1 and "no market source" in refused
    code, missing = run("market", "show", "999999")
    assert code == 1 and "no book 999999" in missing


def test_cli_market_collect_asks_the_sources(run, market_on, shop, offers):
    code, out = run("market", "collect", "--book", str(shop["lotr"]))
    assert code == 0, out
    assert "asked 3 (betterworldbooks): 3 with a price" in out and "valued 5 book(s)" in out
    code, out = run("market", "collect", "--book", "999999")
    assert code == 1 and "no book 999999" in out


@needs_command("report")
def test_cli_report_summary_counts_the_valued_books(run, priced_fellowship):
    assert "1 books valued, 1 from market prices" in run("report", "summary")[1]


def test_deeper_asks_about_more_editions_of_an_unpriced_book_those_of_its_time_first(shop_settings, http, web, monkeypatch, editions_port):
    class Mirror:
        def editions(self, work_key):
            return {"openlibrary:/works/OL1W": [Ed("9780000000011", "eng", 2010), Ed("9780000000028", "eng", 1977), Ed("9780000000035", "fre", 1980),
                                                Ed("9780000000042", "eng", 1983), Ed("9780000000059", None, None)],
                    "openlibrary:/works/OL2W": [Ed("9780000000066", "eng", 1999), Ed("9780000000028", "eng", 1977)]}[work_key]

    mirror = Mirror()
    # a carded book: printed by 1984, so the 1983 printing (in print when the shop bought it) first, later reprints last
    assert market._work_isbns(mirror, ["openlibrary:/works/OL1W", "openlibrary:/works/OL2W"], by=1984, n=8) == [
        "9780000000042", "9780000000028", "9780000000059", "9780000000066", "9780000000011", "9780000000035"]
    assert market._work_isbns(mirror, ["openlibrary:/works/OL1W"], n=2) == ["9780000000011", "9780000000042"]   # no date: newest first

    monkeypatch.setattr(editions_port, "sibling_works", lambda m, key, limit=4: ["openlibrary:/works/OL2W"])
    book = catalog.add_book(title="Old Book", authors=["A. Writer"], work_key="openlibrary:/works/OL1W")
    edition(book, PROBABLE, probable=True)
    assert market.isbns_for(book, mirror) == [(PROBABLE, "probable")]          # a ranked ISBN: no need to look further
    deeper = market.isbns_for(book, mirror, deeper=True)                         # but no used price was found for it
    assert deeper[0] == (PROBABLE, "probable") and len(deeper) == 7 and ("9780000000066", "work") in deeper
    web.offer("9780000000066", used="4.25", used_qty=2)
    market.collect(market.Market(shop_settings, client=http), mirror=mirror, deeper=True)
    value = market.value_of(book)
    assert (value["value_cents"], value["basis"]) == (425, "work")
    assert market.isbns_for(book, mirror, deeper=True) == market.isbns_for(book, mirror)   # priced: kept, nothing more


def test_a_carded_book_prefers_the_printing_of_its_time(editions_port):
    class Mirror:
        def editions(self, work_key):
            return [Ed("9780000000011", "eng", 2010), Ed("9780000000042", "eng", 1979)]

    book = catalog.add_book(title="Old Book", authors=["A. Writer"], work_key="openlibrary:/works/OL1W")
    card(book, received=[{"date": "4-80", "date_iso": "1980-04"}])
    assert market.isbns_for(book, Mirror()) == [("9780000000042", "work"), ("9780000000011", "work")]


def test_a_book_without_a_used_price_is_valued_like_the_priced_books_closest_to_it():
    """Binding, the card's list price and the press: the narrowest group with 20 priced books sets the value."""

    def carded(title: str, list_cents: int | None, *, publisher: str = "Penguin", used: int | None = None, binding: str | None = "paperback") -> int:
        book = catalog.add_book(title=title, binding=binding, publisher=publisher)
        card(book, title=title, list_price_cents=list_cents)
        if used is not None:
            body = f"978{book:09d}"
            isbn = body + str((10 - sum((3 if i % 2 else 1) * int(d) for i, d in enumerate(body)) % 10) % 10)
            edition(book, isbn, probable=True)
            market.store(market.Quote(source="betterworldbooks", isbn13=isbn, found=True, used_cents=used, used_offers=1))
        return book

    for n in range(20):
        carded(f"Cheap {n}", 250, used=500)                        # cards at $0-3
        carded(f"Dearer {n}", 400, used=800)                       # cards at $3-5
    for n in range(19):
        carded(f"Press {n}", 400, publisher="Yale University Press", used=1500)   # too few for a group of their own
    dear = carded("No price, $4 card", 400)
    press = carded("No price, $4 card, a university press", 400, publisher="Yale University Press")
    unbound = carded("No price, no binding, $4 card", 400, binding=None)      # compared across bindings
    unknown = carded("No price, no binding, no card price", None, binding=None)
    market.value_books()
    value = market.value_of(dear)
    assert (value["value_cents"], value["basis"], value["confidence"]) == (800, "similar", "low")
    assert "the median market value of the 20 paperbacks listed at $3–$5 on their cards" in value["explanation"]
    widened = market.value_of(press)["detail"]   # 19 university-press books: too few, so all 39 paperbacks at $3-5
    assert (widened["pool"], widened["list_band"], widened["academic"]) == (39, [300, 499], None)
    across = market.value_of(unbound)
    assert across["value_cents"] == 800 and "the 20 books listed at $3–$5 on their cards" in across["explanation"]
    assert market.value_of(unknown)["detail"]["pool"] == 59   # every priced book, each counted once


def test_every_book_carries_the_base_price_and_a_total(shop_settings, http, shop, offers):
    """The shop's base price ($19.84 unless set) sits beside every book's estimated value; the total is the two added."""
    assert shop_settings.base_price_cents == 1984 and load_settings({"BOOKSTORE_BASE_PRICE": "0"}).base_price_cents == 0
    market.collect(market.Market(shop_settings, client=http))
    lotr = market.value_of(shop["lotr"])
    assert (lotr["value_cents"], lotr["base_cents"], lotr["total_cents"]) == (706, 1984, 2690)
    totals = market.summary()
    assert totals["total_cents"] == totals["value_cents"] + 5 * 1984 and totals["base_cents"] == 1984
    assert totals["top"][0]["total_cents"] == 2690
    inventory.receive(shop["lotr"], quantity=2)
    assert market.summary()["in_stock"] == {"copies": 2, "value_cents": 1412, "total_cents": 5380}
    market.value_books(base_cents=0)                                    # no base price: the total is the value
    assert market.value_of(shop["lotr"])["total_cents"] == 706
    sources = market.summary()["sources"]
    assert [(s["source"], s["asked"], s["found"], s["quotes"]) for s in sources] == [("betterworldbooks", 5, 5, 5)]


@needs("bookstore.analytics.services", "summary")
@needs("bookstore.catalog.search", "parse")
@needs("bookstore.catalog.transfer", "export_books")
def test_the_total_reaches_analytics_search_and_the_csv_export(shop_settings, http, shop, offers):
    import io

    from bookstore.analytics import services as analytics
    from bookstore.catalog import search, transfer

    market.collect(market.Market(shop_settings, client=http))
    totals = market.summary()
    assert analytics.summary()["market"]["total_cents"] == totals["total_cents"]
    item = search.search(search.parse("fellowship"))["items"][0]
    assert (item["base_cents"], item["total_cents"]) == (1984, 2690)
    out = io.StringIO()
    transfer.export_books(out)
    assert "base_price,total" in out.getvalue().splitlines()[0] and "7.06,edition,medium,19.84,26.90" in out.getvalue()
