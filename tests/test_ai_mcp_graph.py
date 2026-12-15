"""Search by meaning, related books, questions, the MCP server and the graph (its export and the shop's
layer). Ollama is faked (``fixtures_market.FakeOllama``); Neo4j is faked by a driver that records the
Cypher it is sent."""

# ruff: noqa: F811 - the fixtures imported from fixtures_market are named again by the tests that use them
from __future__ import annotations

import asyncio
import csv
import gzip
import json
import math
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from bookstore import graph as graphlib
from bookstore.catalog import organize
from bookstore.catalog import services as catalog
from bookstore.catalog.models import BookEmbedding
from bookstore.conf import Settings
from bookstore.core.llm import AIUnavailable, Ollama
from bookstore.library import ai
from bookstore.library import services as booktext
from bookstore.market import services as market
from bookstore.mcp.server import build_server
from bookstore.mcp.tools import Tools, read_only_session, shop_schema

from .fixtures_market import ai_on, card, edition, fake_ollama, needs, ollama, run, search_port  # noqa: F401

pytestmark = pytest.mark.usefixtures("search_port")


@pytest.fixture
def world() -> dict[str, int]:
    """The three books the inventory-card fixtures describe, catalogued with their cards, shelf sections and
    the editions the cards point to (what intake and enrichment leave behind)."""
    austen = catalog.add_book(title="Mansfield Park", authors=["Jane Austen"], publisher="Penguin", published_year=1814,
                              subjects=["Fiction", "England -- Fiction"], work_key="openlibrary:/works/OL10W", binding="paperback")
    dryden = catalog.add_book(title="John Dryden: A Study of His Poetry", authors=["Mark Van Doren"], publisher="Indiana University Press",
                              published_year=1946, subjects=["Poetry", "Criticism and interpretation"], work_key="openlibrary:/works/OL12W",
                              binding="paperback")
    bachofen = catalog.add_book(title="Myth, Religion, and Mother Right", authors=["Johann Jakob Bachofen"], publisher="Princeton University Press",
                                published_year=1967, subjects=["Mythology", "Matriarchy", "Religion"], work_key="openlibrary:/works/OL13W")
    organize.tag(austen, "Brit")
    organize.tag(dryden, "British", "Poet")
    organize.tag(bachofen, "Methodology")
    card(austen, page=2379, title="Mansfield Park", author="Austen, Jane", publisher="Penguin", list_price="3.50", list_price_cents=350,
         binding="paper", section="Brit", received=[{"date": "3-84", "date_iso": "1984-03", "quantity": 2, "quantity_as_written": "2"}],
         inventory=[{"date": "9.84", "date_iso": "1984-09", "sold": None, "on_hand": 2}])
    card(dryden, page=3000, title="JOHN DRYDEN: A STUDY OF HIS POETRY", author="Van Doren, Mark", publisher="Indiana", list_price="1.95",
         list_price_cents=195, binding="paper", section="British / Poet", code="MB22",
         received=[{"date": "4-30-80", "date_iso": "1980-04-30", "quantity": 1, "quantity_as_written": "1"}])
    card(bachofen, page=500, title="MYTH, RELG & MOTHER RIGH T", author="Bashofen, Rachel", publisher="Princeton", list_price="4.45",
         list_price_cents=445, section="METHODOLOGY")
    edition(austen, "9780140430165", probable=True, key="openlibrary:/books/OL100M", publisher="Penguin Books", year=1966)
    edition(dryden, "9780253200853", probable=True, key="openlibrary:/books/OL120M", publisher="Indiana University Press", year=1960)
    return {"austen": austen, "dryden": dryden, "bachofen": bachofen}


def test_embeddings_search_by_meaning_and_related(world, ollama):
    assert ai.embed_catalog(ollama) == {"embedded": 3, "books": 3}
    assert ai.embed_catalog(ollama)["embedded"] == 0             # unchanged books are not embedded again
    catalog.update_book(world["bachofen"], description="On the mother right of the ancients")
    assert ai.embed_catalog(ollama)["embedded"] == 1             # a changed book is
    assert ai.embed_catalog(ollama, force=True, limit=2)["embedded"] == 2
    vec = BookEmbedding.objects.get(book_id=world["austen"]).vector
    assert math.isclose(math.sqrt(sum(float(x) * float(x) for x in vec)), 1.0, rel_tol=1e-4)
    hits = ai.semantic_search(ollama, "mother right myth religion", limit=3)
    assert hits[0]["title"].lower().startswith("myth") and hits[0]["score"] > hits[-1]["score"]
    organize.tag(world["dryden"], "brit")
    rel = ai.related(world["austen"], model=ollama.embed_model)
    assert rel and rel[0]["id"] == world["dryden"] and "shelved in brit" in rel[0]["reasons"]
    assert all(r["id"] != world["austen"] for r in rel)


def test_vectors_of_another_model_are_never_compared(world, ollama):
    ai.embed_catalog(ollama)
    other = BookEmbedding.objects.get(book_id=world["dryden"])
    other.model, other.dims, other.vector = "another-model", 3, [1.0, 0.0, 0.0]
    other.save()
    hits = ai.semantic_search(ollama, "John Dryden poetry", limit=5)
    assert world["dryden"] not in [h["id"] for h in hits] and len(hits) == 2


def test_ask_cites_only_books_it_was_given(world, ollama, fake_ollama):
    ai.embed_catalog(ollama)
    result = ai.ask(ollama, "Which books are about mother right?")
    ids = [int(b["id"]) for b in result["books"]]
    assert ids and 999 not in ids and result["retrieved"] >= len(ids) and result["model"] == ollama.chat_model
    assert "/api/chat" in fake_ollama.calls
    assert "card: list_price 4.45, section METHODOLOGY" in fake_ollama.prompts[-1]   # the card's evidence goes with the book
    with pytest.raises(ValueError, match="ask a question"):
        ai.ask(ollama, "   ")


def test_ai_is_off_without_ollama(api, shop_settings):
    with pytest.raises(AIUnavailable):
        Ollama(shop_settings)
    resp = api.get("/api/v1/search/semantic", {"q": "rabbits"})
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "ai.unavailable"
    assert api.post("/api/v1/ask", {"question": "anything about rabbits?"}, format="json").status_code == 503


def test_api_semantic_related_and_ask(api, world, ai_on):
    ai.embed_catalog(ai_on)
    found = api.get("/api/v1/search/semantic", {"q": "John Dryden poetry"}).json()
    assert found["items"][0]["title"].startswith("John Dryden") and found["model"] == "nomic-embed-text"
    book_id = found["items"][0]["id"]
    assert isinstance(book_id, str)
    organize.tag(world["dryden"], "brit")
    related = api.get(f"/api/v1/books/{book_id}/related")
    assert related.status_code == 200 and related.json()["items"][0]["id"] == str(world["austen"])
    assert "shelved in brit" in related.json()["items"][0]["reasons"]
    assert api.get("/api/v1/books/999999/related").status_code == 404
    answer = api.post("/api/v1/ask", {"question": "poetry criticism"}, format="json").json()
    assert answer["answer"] and all(b["id"] != "999" for b in answer["books"])
    assert api.post("/api/v1/ask", {"question": "?"}, format="json").status_code == 422
    assert api.get("/api/v1/search/semantic", {"q": "x"}).status_code == 422


def test_ask_is_rate_limited(api, world, ai_on):
    codes = [api.post("/api/v1/ask", {"question": "poetry criticism"}, format="json").status_code for _ in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429


def test_cli_embed_and_ask(run, world, ai_on):
    code, out = run("embed")
    assert code == 0, out
    assert "embedded 3 book(s) with nomic-embed-text; 3 in the catalog" in out and "embedded 0 page(s)" in out
    code, out = run("ask", "Which", "books", "are", "about", "mother", "right?")
    assert code == 0 and "[" in out and "999" not in out.split("\n", 1)[1]
    code, out = run("ask", "poetry", "--json")
    assert code == 0 and json.loads(out)["books"]


def test_cli_ai_is_off_without_ollama(run, world):
    code, out = run("embed")
    assert code == 1 and "BOOKSTORE_OLLAMA_URL" in out


# ---------------------------------------------------------------- the MCP server

def test_mcp_tools_without_a_mirror_or_a_graph(shop_settings, world):
    tools = Tools(shop_settings)
    assert tools.shop_search("austen")["books"][0]["title"] == "Mansfield Park"
    book = tools.shop_book(world["austen"])
    assert book["title"] == "Mansfield Park" and book["value"] is None and book["rarity"] is None
    assert tools.shop_book(999999) == {"book_id": 999999, "found": False}
    with pytest.raises(ValueError, match="read-only"):
        tools.graph_query("MATCH (n) DETACH DELETE n")
    with pytest.raises(RuntimeError, match="no graph"):
        tools.related_works("OL10W")
    with pytest.raises(RuntimeError, match="no Open Library mirror"):
        tools.search_books(title="Mansfield Park")
    with pytest.raises(ValueError, match="not a work id"):
        tools.related_works("Mansfield Park")
    about = tools.about()
    assert "Graph schema" in about and "Shop catalog: 3 books" in about and "Open Library mirror: unavailable" in about
    assert "book_values(book_id -> books, value_cents" in about and "book_pages(" in about and "users" not in shop_schema()


def test_mcp_semantic_search_without_a_graph_uses_the_shops_embeddings(shop_settings, world, ollama):
    ai.embed_catalog(ollama)
    tools = Tools(shop_settings)
    tools._ollama = ollama
    found = tools.semantic_search("mother right myth religion", limit=2)
    assert found[0]["title"].startswith("Myth") and "score" in found[0]
    assert tools.ask_shop("Which books are about mother right?")["books"]


def test_mcp_server_lists_its_tools_and_explains_a_missing_part(shop_settings):
    from mcp.server.mcpserver.exceptions import ToolError

    server = build_server(shop_settings)
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"search_books", "book_by_isbn", "work_editions", "graph_query", "shop_book", "semantic_search", "ask_shop",
            "search_inside_books", "book_market_value", "market_summary"} <= names
    with pytest.raises(ToolError, match="no graph"):                     # a missing part is explained, not hidden
        asyncio.run(server.call_tool("related_works", {"work_id": "OL10W"}))
    with pytest.raises(ToolError, match="read-only"):
        asyncio.run(server.call_tool("graph_query", {"cypher": "CREATE (n)"}))


def test_the_mcp_servers_database_sessions_are_read_only():
    from django.db import connection

    read_only_session(sender=None, connection=connection)
    try:
        with connection.cursor() as cur:
            cur.execute("SHOW default_transaction_read_only")
            assert cur.fetchone()[0] == "on"
    finally:
        with connection.cursor() as cur:
            cur.execute("RESET default_transaction_read_only")


@pytest.fixture
def mirror_file(tmp_path_factory):
    """The enrich port's test mirror, built from its tiny dumps."""
    mirror = pytest.importorskip("bookstore.enrich.mirror", reason="needs bookstore.enrich.mirror from the enrich port")
    dumps = pytest.importorskip("tests.test_mirror", reason="needs tests/test_mirror.py (write_dumps) from the enrich port")
    root = tmp_path_factory.mktemp("ol")
    mirror.build(dumps.write_dumps(root / "dumps"), root / "ol.sqlite", jobs=1, progress=lambda _: None)
    return root / "ol.sqlite"


@needs("bookstore.enrich.editions", "publisher_match", "binding_family")
def test_mcp_tools_and_server(shop_settings, world, mirror_file, ollama):
    from mcp.server.mcpserver.exceptions import ToolError

    from tests.test_mirror import PENGUIN_MP

    settings = shop_settings.override(openlibrary_mirror=mirror_file)
    tools = Tools(settings)
    tools._ollama = ollama
    found = tools.search_books(title="Mansfield Park", author="Austen, Jane")
    assert found[0]["work_id"] == "OL10W" and found[0]["editions"] == 3
    hit = tools.book_by_isbn(PENGUIN_MP)
    assert hit["found"] and hit["edition"]["publishers"] == ["Penguin Books"] and hit["in_shop"]
    assert tools.work_details("OL13W")["description"] == "Selected writings."
    eds = tools.work_editions("OL10W", publisher="Penguin", before_year=1984, format="paper")
    assert [e["edition_id"] for e in eds] == ["OL100M"]
    assert tools.author_works("Van Doren, Mark")[0]["work_id"] == "OL12W"
    assert tools.shop_search("austen")["books"][0]["title"] == "Mansfield Park"
    shop_book = tools.shop_book(int(tools.shop_search("austen")["books"][0]["id"]))
    assert shop_book["editions"][0]["probable"]
    assert "Graph schema" in tools.about() and "Open Library mirror: {" in tools.about()

    server = build_server(settings)
    with pytest.raises(ToolError, match="no graph"):
        asyncio.run(server.call_tool("related_works", {"work_id": "OL10W"}))
    result = asyncio.run(server.call_tool("search_books", {"title": "John Dryden"}))
    assert "OL12W" in json.dumps(result.model_dump() if hasattr(result, "model_dump") else result, default=str)


# ---------------------------------------------------------------- the graph

def small_mirror(path: Path) -> Path:
    """A mirror file with just the tables and columns the graph export reads: three works, their authors,
    and four editions (one in a series, one with two ISBNs)."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, birth_date TEXT, death_date TEXT);
        CREATE TABLE works (id INTEGER PRIMARY KEY, title TEXT, subtitle TEXT, author_ids TEXT, first_publish_year INTEGER,
                            edition_count INTEGER, cover_id INTEGER, description TEXT, subjects TEXT);
        CREATE TABLE editions (id INTEGER PRIMARY KEY, work_id INTEGER, title TEXT, publish_year INTEGER, publish_date TEXT,
                               physical_format TEXT, pages INTEGER, isbn13 TEXT, isbn10 TEXT, cover_id INTEGER, language TEXT,
                               lc_class TEXT, dewey TEXT, publishers TEXT, series TEXT);
        CREATE TABLE isbns (isbn13 TEXT, edition_id INTEGER);
        INSERT INTO authors VALUES (1, 'Jane Austen', '1775', '1817'), (2, 'Mark Van Doren', NULL, NULL), (3, 'Johann Jakob Bachofen', NULL, NULL);
        INSERT INTO works VALUES (10, 'Mansfield Park', NULL, '[1]', 1814, 3, 555, 'A novel.', '["Fiction", "England -- Fiction", "fiction."]'),
                                 (12, 'John Dryden', 'A Study of His Poetry', '[2]', 1920, 2, NULL, NULL, '["Poetry"]'),
                                 (13, 'Myth, Religion, and Mother Right', NULL, '[3]', 1967, 1, NULL, 'Selected writings.', NULL);
        INSERT INTO editions VALUES
          (100, 10, 'Mansfield Park', 1966, '1966', 'Paperback', 480, '9780140430165', '0140430164', 777, 'eng', NULL, NULL, 'Penguin Books', 'Penguin English library'),
          (101, 10, 'Mansfield Park', 1970, '1970', 'Hardcover', 500, NULL, NULL, NULL, 'eng', NULL, NULL, 'Oxford University Press', NULL),
          (102, 10, 'Mansfield Park', 1990, '1990', NULL, NULL, NULL, NULL, NULL, 'fre', NULL, NULL, 'Gallimard; Folio Inc.', NULL),
          (120, 12, 'John Dryden', 1960, '1960', 'Paperback', 300, '9780253200853', NULL, NULL, 'eng', 'PR3424', '821.4', 'Indiana University Press', 'Midland books ; MB 22');
        INSERT INTO isbns VALUES ('9780140430165', 100), ('9780140430166', 100), ('9780253200853', 120);
    """)
    conn.commit()
    conn.close()
    return path


def read_csv(folder: Path, name: str) -> list[list[str]]:
    with gzip.open(folder / name, "rt", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def test_graph_export_writes_neo4j_import_csvs_with_the_shops_layer(tmp_path, world):
    out = tmp_path / "graph"
    counts = graphlib.export(small_mirror(tmp_path / "ol.sqlite"), out, shop=True, progress=lambda _: None)
    assert counts["nodes/works.csv.gz"] == 3 and counts["nodes/editions.csv.gz"] == 4 and counts["relationships/wrote.csv.gz"] == 3
    assert counts["nodes/shop_books.csv.gz"] == 3 and counts["nodes/cards.csv.gz"] == 3 and counts["relationships/is_work.csv.gz"] == 3
    assert json.loads((out / "counts.json").read_text()) == counts
    works = read_csv(out, "nodes/works.csv.gz")
    assert works[0][:3] == ["id:ID(Work)", "key", "title"] and any(r[2] == "Mansfield Park" and r[5] == "3" for r in works[1:])
    assert [r[0] for r in read_csv(out, "relationships/about.csv.gz")[1:]].count("10") == 2   # "fiction." is "Fiction" again
    publishers = {r[0]: r[1] for r in read_csv(out, "nodes/publishers.csv.gz")[1:]}
    assert publishers["penguin books"] == "Penguin Books" and publishers["gallimard"] == "Gallimard"   # "Books" stays: only legal words go
    assert ["120", "midland books", "MB 22", "IN_SERIES"] in read_csv(out, "relationships/in_series.csv.gz")
    penguin = next(r for r in read_csv(out, "nodes/editions.csv.gz")[1:] if r[0] == "100")
    assert penguin[9] == "9780140430165|9780140430166"                    # the isbns array, | delimited
    probable = read_csv(out, "relationships/probable_edition.csv.gz")
    assert any(r[0] == str(world["austen"]) and r[1] == "100" and r[4] == "true" for r in probable[1:])
    books = {r[0]: r for r in read_csv(out, "nodes/shop_books.csv.gz")[1:]}
    assert books[str(world["austen"])][2] == "Jane Austen" and books[str(world["austen"])][7] == "false"   # not verified by a person
    cards = {r[0]: r for r in read_csv(out, "nodes/cards.csv.gz")[1:]}
    austen_card = next(r for r in cards.values() if r[1] == "2379")
    assert austen_card[12] == "3-84 x2" and austen_card[13] == "9.84: sold None, on hand 2"
    assert {r[0] for r in read_csv(out, "nodes/sections.csv.gz")[1:]} == {"brit", "british", "poet", "methodology"}
    assert graphlib.work_text("Mansfield Park", None, ["Jane Austen"], 1814, ["Fiction"], None) == \
        "Mansfield Park. by Jane Austen. first published 1814. subjects: Fiction"


class FakeGraph:
    """Records the Cypher a sync sends, with its rows."""

    database = "neo4j"

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        graph = self

        class Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def run(self, cypher, **params):
                graph.sent.append((" ".join(cypher.split()), params))
                return SimpleNamespace(consume=lambda: None)

        self.driver = SimpleNamespace(session=lambda database: Session())

    def rows(self, marker: str) -> list[dict]:
        """The rows sent with the statements that contain ``marker``."""
        return [row for cypher, params in self.sent if marker in cypher for row in params.get("rows", [])]


def test_graph_sync_rewrites_the_shops_layer(world, shop_settings, http, web):
    from .test_booktext import ocrmd_json

    booktext.attach(world["austen"], booktext.from_json(ocrmd_json()))
    web.offer("9780140430165", used="5.00", used_qty=2)
    market.collect(market.Market(shop_settings, client=http))
    fake = FakeGraph()
    counts = graphlib.sync_shop(fake)
    assert counts == {"books": 3, "cards": 3, "sections": 4, "editions": 2, "chapters": 3}
    assert fake.sent[0][0] == "MATCH (n) WHERE n:ShopBook OR n:Card OR n:Section OR n:Chapter DETACH DELETE n"
    books = {r["id"]: r for r in fake.rows("CREATE (b:ShopBook")}
    austen = books[world["austen"]]
    assert (austen["work"], austen["value_cents"], austen["value_basis"], austen["total_cents"]) == (10, 500, "edition", 500 + 1984)
    assert austen["authors"] == "Jane Austen" and austen["verified"] is False
    chapters = fake.rows("CREATE (c:Chapter")
    assert [c["title"] for c in chapters] == ["Front matter", "Chapter I", "Chapter II"] and chapters[1]["first_page"] == "1"
    assert {e["edition"] for e in fake.rows("(e:Edition")} == {100, 120}
    assert {t["tag"] for t in fake.rows("MERGE (s:Section")} == {"brit", "british", "poet", "methodology"}
    assert {c["page"] for c in fake.rows("CREATE (c:Card")} == {2379, 3000, 500}


def test_graph_commands_say_when_there_is_no_graph_or_mirror(run, tmp_path, monkeypatch, world):
    code, out = run("graph", "sync-shop")
    assert code == 1 and "no graph: set BOOKSTORE_NEO4J_URI" in out
    code, out = run("graph", "export", str(tmp_path / "graph"))
    assert code == 1 and "no mirror" in out
    mirror = SimpleNamespace(path=small_mirror(tmp_path / "ol.sqlite"))
    monkeypatch.setattr(market, "open_mirror", lambda settings: mirror)
    code, out = run("graph", "export", str(tmp_path / "graph"), "--shop")
    assert code == 0, out
    assert "rows in 18 files; load them with tools/graph/load_neo4j.sh" in out


def test_graph_connect_needs_its_settings():
    with pytest.raises(graphlib.GraphUnavailable, match="no graph") as err:
        graphlib.connect(Settings(app_env="test"))
    assert err.value.code == "graph.unavailable" and isinstance(err.value, RuntimeError)


@needs("bookstore.enrich.mirror", "build")
def test_graph_export_of_the_test_mirror(tmp_path, world, mirror_file):
    out = tmp_path / "graph"
    counts = graphlib.export(mirror_file, out, shop=True, progress=lambda _: None)
    assert counts["nodes/works.csv.gz"] == 5 and counts["nodes/editions.csv.gz"] == 7
    assert counts["relationships/wrote.csv.gz"] == 4 and counts["nodes/shop_books.csv.gz"] == 3
    works = read_csv(out, "nodes/works.csv.gz")
    assert works[0][:3] == ["id:ID(Work)", "key", "title"] and any(r[2] == "Mansfield Park" and r[5] == "3" for r in works[1:])
    publishers = {r[0]: r[1] for r in read_csv(out, "nodes/publishers.csv.gz")[1:]}
    assert publishers["penguin books"] == "Penguin Books"                 # "Books" stays: only legal words go
    assert ["120", "midland books", "MB 22", "IN_SERIES"] in read_csv(out, "relationships/in_series.csv.gz")
    penguin = next(r for r in read_csv(out, "nodes/editions.csv.gz")[1:] if r[0] == "100")
    assert penguin[9].count("|") == 0 and penguin[9].startswith("978")    # isbns array, | delimited
    probable = read_csv(out, "relationships/probable_edition.csv.gz")
    assert any(r[1] == "100" and r[4] == "true" for r in probable[1:])
