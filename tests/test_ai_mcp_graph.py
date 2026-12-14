"""Search by meaning, related books, questions, local covers, the MCP server and the graph export.

Ollama is faked with httpx's MockTransport: embeddings are a bag of hashed words (so texts that share
words are close), and the chat model answers by citing the first book in its context plus one it
was never given, which the answer must not keep."""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import json
import math
import re
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from bookstore import ai, intake
from bookstore.api import create_app
from bookstore.covers import Localizer, cover_ids, fetch
from bookstore.enrich import editions
from bookstore.enrich.mirror import build
from bookstore.graph import export, work_text
from bookstore.mcp_server import Tools, build_server
from bookstore.scan.cards import iter_folder

from .test_cards_enrich import AUSTEN, DRYDEN, PNG, page
from .test_mirror import PENGUIN_MP, write_dumps

DIMS = 64


def bag(text: str) -> list[float]:
    vec = [0.0] * DIMS
    for word in re.findall(r"[a-z]{3,}", text.lower()):
        vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIMS] += 1.0
    return vec


class FakeOllama:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append(request.url.path)
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [bag(t.split(": ", 1)[-1]) for t in body["input"]]})
        if request.url.path == "/api/chat":
            ids = re.findall(r"^\[(\d+)\]", body["messages"][1]["content"], re.M)
            return httpx.Response(200, json={"message": {"content": json.dumps(
                {"answer": f"Try [{ids[0]}]; also [999], which does not exist.", "book_ids": [int(ids[0]), 999]})}})
        return httpx.Response(404)


@pytest.fixture(scope="module")
def mirror_file(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("ol")
    build(write_dumps(root / "dumps"), root / "ol.sqlite", jobs=1, progress=lambda _: None)
    return root / "ol.sqlite"


@pytest.fixture()
def world(tmp_path, mirror_file, make_lookup):
    """A shop database on disk with the two cards matched and enriched, and a fake Ollama."""
    from bookstore.config import Settings
    from bookstore.db import connect

    cards = tmp_path / "cards"
    (cards / "json").mkdir(parents=True)
    (cards / "pages").mkdir()
    bach = page(500, author="Bashofen, Rachel", authors=["Bashofen, Rachel"], title="MYTH, RELG & MOTHER RIGH T",
                publisher="Princeton", list_price="4.45", list_price_cents=445, section="METHODOLOGY",
                received=[{"date": "4-4-78", "date_iso": "1978-04-04", "quantity": 1, "quantity_as_written": "1"}])
    for data in (AUSTEN, DRYDEN, bach):
        (cards / "json" / f"page-{data['page']:04d}.json").write_text(json.dumps(data))
        (cards / "pages" / f"page-{data['page']:04d}.png").write_bytes(PNG)
    fake = FakeOllama()
    settings = Settings(db_path=tmp_path / "shop.db", openlibrary_mirror=mirror_file, card_images=cards, request_interval=0.0,
                        providers=("openlibrary",), ollama_url="http://ollama.test", embed_model="nomic-embed-text")
    conn = connect(settings.db_path)
    lookup = make_lookup(openlibrary_mirror=mirror_file)
    for _, obs in iter_folder(cards):
        intake.record(conn, obs)
    intake.process_pending(conn, settings, lookup)
    for scan in intake.list_scans(conn, status="review"):           # Bachofen: accept the best candidate by hand
        intake.accept(conn, scan["id"], candidate=0)
    editions.enrich_all(conn, lookup.mirror, only_cards=True)
    ollama = ai.Ollama(settings, client=httpx.Client(transport=httpx.MockTransport(fake.handler), base_url="http://ollama.test"))
    yield {"conn": conn, "settings": settings, "ollama": ollama, "fake": fake, "lookup": lookup, "tmp": tmp_path}
    conn.close()


def test_embeddings_search_by_meaning_and_related(world):
    conn, ollama = world["conn"], world["ollama"]
    assert ai.embed_catalog(conn, ollama)["embedded"] == 3
    assert ai.embed_catalog(conn, ollama)["embedded"] == 0             # unchanged books are not embedded again
    vec = ai._unpack(conn.execute("SELECT vector FROM book_embeddings LIMIT 1").fetchone()["vector"])
    assert math.isclose(math.sqrt(sum(x * x for x in vec)), 1.0, rel_tol=1e-4)
    hits = ai.semantic_search(conn, ollama, "mother right myth religion", limit=3)
    assert hits[0]["title"].lower().startswith("myth") and hits[0]["score"] > hits[-1]["score"]
    austen = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-2379'").fetchone()["book_id"]
    dryden = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-3000'").fetchone()["book_id"]
    catalog_tag = __import__("bookstore.organize", fromlist=["tag"]).tag
    catalog_tag(conn, dryden, "brit")
    rel = ai.related(conn, austen, model=ollama.embed_model)
    assert rel and rel[0]["id"] == dryden and "shelved in brit" in rel[0]["reasons"]


def test_ask_cites_only_books_it_was_given(world):
    conn, ollama = world["conn"], world["ollama"]
    ai.embed_catalog(conn, ollama)
    result = ai.ask(conn, ollama, "Which books are about mother right?")
    ids = [int(b["id"]) for b in result["books"]]
    assert ids and 999 not in ids and result["retrieved"] >= len(ids)
    assert "/api/chat" in world["fake"].calls


def test_ai_is_off_without_ollama(conn, settings):
    with pytest.raises(ai.AIUnavailable):
        ai.Ollama(settings)
    with TestClient(create_app(settings, conn=conn)) as client:
        resp = client.get("/api/v1/search/semantic", params={"q": "rabbits"})
        assert resp.status_code == 503 and resp.json()["error"]["code"] == "ai.unavailable"


def test_api_semantic_related_and_ask(world):
    state_settings = world["settings"]
    app = create_app(state_settings, conn=world["conn"], lookup=world["lookup"])
    app.state.bookstore._ollama = world["ollama"]
    ai.embed_catalog(world["conn"], world["ollama"])
    with TestClient(app) as client:
        found = client.get("/api/v1/search/semantic", params={"q": "John Dryden poetry"}).json()["items"]
        assert found[0]["title"].startswith("John Dryden")
        book_id = found[0]["id"]
        assert client.get(f"/api/v1/books/{book_id}/related").status_code == 200
        answer = client.post("/api/v1/ask", json={"question": "poetry criticism"}).json()
        assert answer["answer"] and all(b["id"] != "999" for b in answer["books"])


def test_covers_fetch_and_local_urls(world):
    conn, tmp = world["conn"], world["tmp"]
    ids = cover_ids(conn)
    assert any(777 in v or 555 in v for v in ids.values())             # the Penguin edition's or the work's cover
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/b/id/555-" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=b"\xff\xd8" + b"0" * 500, headers={"content-type": "image/jpeg"})

    folder = tmp / "covers"
    tally = fetch(conn, folder, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert tally["downloaded"] >= 2 and tally["missing"] >= 2 and (folder / "777-M.jpg").exists()
    assert fetch(conn, folder, client=httpx.Client(transport=httpx.MockTransport(handler)))["downloaded"] == 0
    local = Localizer(folder)
    assert local("https://covers.openlibrary.org/b/id/777-M.jpg") == "/covers/777-M.jpg"
    assert local("https://covers.openlibrary.org/b/id/555-M.jpg").startswith("https://")
    app = create_app(replace(world["settings"], covers_dir=folder), conn=conn, lookup=world["lookup"])
    with TestClient(app) as client:
        austen = conn.execute("SELECT book_id FROM scans WHERE source_ref = 'page-2379'").fetchone()["book_id"]
        book = client.get(f"/api/v1/books/{austen}").json()
        assert book["editions"][0]["cover_url"] == "/covers/777-M.jpg"
        assert client.get("/covers/777-M.jpg").status_code == 200


def test_mcp_tools_and_server(world):
    tools = Tools(world["settings"])
    tools._ollama = world["ollama"]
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
    assert shop_book["cards"][0]["page"] == 2379 and shop_book["editions"][0]["probable"]
    with pytest.raises(ValueError, match="read-only"):
        tools.graph_query("MATCH (n) DETACH DELETE n")
    with pytest.raises(RuntimeError, match="no graph"):
        tools.related_works("OL10W")
    assert "Graph schema" in tools.about()

    server = build_server(world["settings"])
    server.tools_impl._ollama = world["ollama"]
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"search_books", "book_by_isbn", "work_editions", "graph_query", "shop_book", "semantic_search", "ask_shop"} <= names
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="no graph"):                     # a missing part is explained, not hidden
        asyncio.run(server.call_tool("related_works", {"work_id": "OL10W"}))
    result = asyncio.run(server.call_tool("search_books", {"title": "John Dryden"}))
    assert "OL12W" in json.dumps(result.model_dump() if hasattr(result, "model_dump") else result, default=str)


def test_graph_export_writes_neo4j_import_csvs(world, mirror_file):
    out = world["tmp"] / "graph"
    counts = export(mirror_file, out, shop_db=world["settings"].db_path, progress=lambda _: None)
    assert counts["nodes/works.csv.gz"] == 5 and counts["nodes/editions.csv.gz"] == 7
    assert counts["relationships/wrote.csv.gz"] == 4 and counts["nodes/shop_books.csv.gz"] == 3

    def read(name: str) -> list[list[str]]:
        with gzip.open(out / name, "rt", encoding="utf-8") as fh:
            return list(csv.reader(fh))

    works = read("nodes/works.csv.gz")
    assert works[0][:3] == ["id:ID(Work)", "key", "title"] and any(r[2] == "Mansfield Park" and r[5] == "3" for r in works[1:])
    publishers = {r[0]: r[1] for r in read("nodes/publishers.csv.gz")[1:]}
    assert publishers["penguin books"] == "Penguin Books"                 # "Books" stays: only legal words go
    series = read("relationships/in_series.csv.gz")
    assert ["120", "midland books", "MB 22", "IN_SERIES"] in series
    editions_rows = read("nodes/editions.csv.gz")
    penguin = next(r for r in editions_rows[1:] if r[0] == "100")
    assert penguin[9].count("|") == 0 and penguin[9].startswith("978")    # isbns array, | delimited
    probable = read("relationships/probable_edition.csv.gz")
    assert any(r[1] == "100" and r[4] == "true" for r in probable[1:])
    assert "Mansfield Park" in work_text("Mansfield Park", None, ["Jane Austen"], 1814, ["Fiction"], None)
