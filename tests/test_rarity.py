"""Signs of rarity: no copy on offer, a seller's asking price, a high value, few editions, an old
printing, a dear card price; a score, a level and a reason for each sign."""

from __future__ import annotations

from fastapi.testclient import TestClient

from bookstore import catalog, intake, market, rarity, search
from bookstore.api import create_app
from bookstore.models import Observation

from .test_market import edition


def carded(conn, title: str, isbn: str, *, editions: int, list_cents: int, **quote) -> int:
    book = catalog.add_book(conn, title=title, authors=["A. Writer"], binding="hardcover")
    catalog.update_book(conn, book, edition_count=editions)
    scan, _ = intake.record(conn, Observation(source="card", source_ref=title, title=title, raw={"card": {"list_price_cents": list_cents}}))
    conn.execute("UPDATE scans SET status = 'accepted', book_id = ? WHERE id = ?", (book, scan))
    edition(conn, book, isbn, probable=True)
    market.store(conn, market.Quote(source="betterworldbooks", isbn13=isbn, found=True, **quote))
    return book


def test_rare_and_scarce_books_and_why(conn, settings, lookup):
    monster = carded(conn, "The Hawkline Monster", "9780671218096", editions=1, list_cents=2500, market_cents=33749)   # nobody offers one
    common = carded(conn, "Watership Down", "9780380002931", editions=300, list_cents=225, used_cents=596, used_offers=156)
    scarce = carded(conn, "Las Monjas", "9780806108605", editions=3, list_cents=1200, used_cents=4473, used_offers=1)
    # a common book whose other, out-of-print edition carries a seller's $793.13: that price is not this copy's
    fellowship = carded(conn, "The Fellowship of the Ring", "9780345272584", editions=40, list_cents=295, used_cents=706, used_offers=1)
    edition(conn, fellowship, "9780345248275", rank=1)
    market.store(conn, market.Quote(source="betterworldbooks", isbn13="9780345248275", found=True, market_cents=79313))
    valued = market.value_books(conn)
    assert valued["rarity"] == {"rare": 1, "scarce": 1}
    assert rarity.rarity_of(conn, fellowship)["asking_cents"] is None and rarity.rarity_of(conn, fellowship)["level"] is None

    rare = rarity.rarity_of(conn, monster)
    assert (rare["level"], rare["score"], rare["asking_cents"]) == ("rare", 75, 33749)
    assert [s["code"] for s in rare["signals"]] == ["no_copy", "asking", "one_edition", "dear"]
    assert "a seller asks $337.49 where nobody offers a copy" in [s["text"] for s in rare["signals"]]
    assert rarity.rarity_of(conn, common) is None                      # 156 copies on offer, 300 editions: nothing rare about it
    middling = rarity.rarity_of(conn, scarce)
    assert (middling["level"], middling["score"]) == ("scarce", 35) and [s["code"] for s in middling["signals"]] == ["one_copy", "value", "few_editions"]
    assert [b["title"] for b in rarity.rarest(conn)] == ["The Hawkline Monster", "Las Monjas"]

    def titles(**options):
        query = search.parse("", **{k: v for k, v in options.items() if k not in ("sort", "group")})
        query.sort, query.group = options.get("sort"), options.get("group")
        return [(i["title"], i.get("group_label")) for i in search.search(conn, query)["items"]]

    assert titles(rarity="rare") == [("The Hawkline Monster", None)]
    assert titles(rarity="scarce", sort="rarity") == [("The Hawkline Monster", None), ("Las Monjas", None)]
    assert titles(group="rarity")[-1] == ("Watership Down", "No sign of rarity")
    assert search.facets(conn)["show"]["rare"] == 1 and search.facets(conn)["show"]["scarce"] == 2

    with TestClient(create_app(settings, conn=conn, lookup=lookup)) as client:
        book = client.get(f"/api/v1/books/{monster}").json()
        assert book["rarity"]["level"] == "rare" and len(book["rarity"]["signals"]) == 4
        assert client.get("/api/v1/search", params={"rarity": "rare"}).json()["books"] == 1
        assert client.get("/api/v1/search", params={"rarity": "unheard-of"}).status_code == 422
        summary = client.get("/api/v1/market").json()
        assert summary["rarity"] == {"rare": 1, "scarce": 1} and summary["rare"][0]["title"] == "The Hawkline Monster"
        assert client.get(f"/api/v1/books/{monster}/market").json()["rarity"]["score"] == 75
