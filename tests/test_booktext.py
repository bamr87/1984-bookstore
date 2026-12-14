"""Text from inside the books: ocrmd's exports and destination contract, chapters, the copyright page as
edition evidence, search inside the books, page embeddings and Ask, the MCP tools and the CLI.

The fixture is an ocrmd export of a copy of Mansfield Park: a title page, a copyright page printing the
Oxford edition's ISBN, a contents page, two chapters (one page with an unresolved disagreement), and an
illegible page."""

from __future__ import annotations

import json
import re
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from bookstore import ai, booktext, catalog
from bookstore import isbn as isbnlib
from bookstore.api import create_app
from bookstore.cli import app as cli_app
from bookstore.db import connect
from bookstore.enrich import editions
from bookstore.enrich.mirror import Mirror, build
from bookstore.mcp_server import Tools

from .test_ai_mcp_graph import FakeOllama
from .test_mirror import OXFORD_MP, write_dumps

OXFORD_13 = isbnlib.to_isbn13(OXFORD_MP)
OXFORD_PRINTED = f"0-19-{OXFORD_MP[3:9]}-{OXFORD_MP[9]}"

COPYRIGHT = f"""Oxford University Press, Walton Street, Oxford OX2 6DP

© Oxford University Press 1970

First published 1970. Second impression 1975

ISBN {OXFORD_PRINTED} (cloth)

Library of Congress Catalog Card Number: 70-123456

All rights reserved. Printed in Great Britain by the Alden Press.

10 9 8 7 6 5 4 3 2"""

PAGES = [
    (1, None, None, "verified", "# MANSFIELD PARK\n\nJANE AUSTEN\n\nOXFORD UNIVERSITY PRESS"),
    (2, "iv", None, "verified", COPYRIGHT),
    (3, "v", None, "verified", "CONTENTS\n\nVolume I ... 1\n\nVolume II ... 151"),
    (4, "1", "Chapter I", "verified",
     "About thirty years ago, Miss Maria Ward, of Huntingdon, with only seven thousand pounds, had the good luck "
     "to captivate Sir Thomas Bertram, of Mansfield Park, in the county of Northampton."),
    (5, "2", None, "flagged",
     "The little girl performed her long journey in safety; and at Northampton was met by Mrs. Norris. "
     "Fanny ==[Price]==[^ocrmd-1] was at this time just ten years old.\n\n[^ocrmd-1]: ocr=\"Prlce\" llm=\"Price\" — unresolved"),
    (6, "3", "Chapter II", "verified",
     "The little girl was much grieved at leaving her home, and the theatricals at Mansfield were long in coming.\n\n"
     "![figure](../figures/pid0006-1.png)"),
    (7, "4", None, "illegible", ""),
]


def ocrmd_json(slug: str = "mansfield", *, isbn: str | None = None, pages=PAGES, title: str = "Mansfield Park") -> dict:
    rows = []
    for seq, label, chapter, status, body in pages:
        rows.append({"id": f"pid{seq:04d}", "sequence": seq, "page_label": label, "status": status,
                     "frontmatter": {"ocrmd": 1, "id": f"pid{seq:04d}", "sequence": seq, "kind": "book_page", "page_label": label,
                                     "context": {"title": title, "chapter": chapter, "section": None, "running_head": None},
                                     "verification": {"status": status, "agreement": 0.96}},
                     "body": body, "layout": None})
    return {"ocrmd": 1, "document": slug, "meta": {"slug": slug, "title": title, "author": ["Jane Austen"], "isbn": isbn},
            "pages": rows, "extractions": {}}


def ocrmd_jsonl(slug: str = "mansfield") -> str:
    lines = []
    for seq, label, chapter, status, body in PAGES:
        lines.append(json.dumps({"document": slug, "sequence": seq, "page_id": f"pid{seq:04d}", "page_label": label, "status": status,
                                 "kind": "book_page", "context": {"chapter": chapter}, "text": body,
                                 "unresolved": body.count("==["), "verification": {"agreement": 0.96}}))
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module")
def mirror_file(tmp_path_factory):
    root = tmp_path_factory.mktemp("ol")
    build(write_dumps(root / "dumps"), root / "ol.sqlite", jobs=1, progress=lambda _: None)
    return root / "ol.sqlite"


@pytest.fixture()
def book(conn) -> int:
    return catalog.add_book(conn, title="Mansfield Park", authors=["Jane Austen"], work_key="openlibrary:/works/OL10W")


def test_both_exports_read_the_same_and_chapters_carry_forward():
    doc = booktext.from_json(ocrmd_json())
    lines = booktext.from_jsonl(ocrmd_jsonl().splitlines())
    assert [p["sequence"] for p in doc.pages] == [p["sequence"] for p in lines.pages] == [1, 2, 3, 4, 5, 6, 7]
    assert [p["text"] for p in doc.pages] == [p["text"] for p in lines.pages]
    flagged = doc.pages[4]
    assert "Fanny Price was" in flagged["text"] and "ocrmd-1" not in flagged["text"]      # the model's reading, no footnote
    assert flagged["unresolved"] == 1 and "==[Price]==" in flagged["markdown"]           # ocrmd's Markdown is kept as written
    assert "figure" not in doc.pages[5]["text"] and "figures/" in doc.pages[5]["markdown"]  # a figure's crop is not text
    assert doc.pages[0]["text"].startswith("MANSFIELD PARK") and doc.pages[0]["markdown"].startswith("# ")  # nor a heading mark
    runs = booktext.chapters(doc.pages)
    assert [(c["title"], c["first_sequence"], c["last_sequence"]) for c in runs] == [
        ("Front matter", 1, 3), ("Chapter I", 4, 5), ("Chapter II", 6, 7)]
    assert runs[1]["first_label"] == "1" and runs[1]["last_label"] == "2" and runs[1]["words"] > 30
    assert booktext.page_role(COPYRIGHT) == "copyright" and booktext.page_role(PAGES[2][4]) == "contents"
    with pytest.raises(booktext.BookTextError, match="not an ocrmd"):
        booktext.from_json({"pages": []})
    with pytest.raises(booktext.BookTextError, match="one document"):
        booktext.from_jsonl([ocrmd_jsonl("a").splitlines()[0], ocrmd_jsonl("b").splitlines()[0]])


def test_copyright_facts_count_only_digits_both_readings_agreed_on():
    pages = [dict(p, role="copyright") for p in booktext.from_json(ocrmd_json()).pages if p["sequence"] == 2]
    facts = booktext.copyright_facts(pages)
    assert facts["isbns"] == [{"isbn13": OXFORD_13, "sequence": 2, "qualifier": "cloth"}]
    assert facts["copyright_years"] == [1970] and facts["printing"] == 2 and facts["lccn"] == "70-123456"
    assert facts["printed_in"] == "Great Britain" and facts["editions"] == ["Second impression 1975"]

    disputed = COPYRIGHT.replace(OXFORD_PRINTED, f"0-19-25==[0]==[^ocrmd-1]015-{OXFORD_MP[9]}")
    page = booktext.page_record(2, page_id="x", label="iv", status="flagged", context={}, agreement=0.9, kind=None, markdown=disputed)
    assert booktext.copyright_facts([dict(page, role="copyright")])["isbns"] == []        # a disputed digit is no evidence
    ocr_only = booktext.page_record(2, page_id="x", label="iv", status="unverified", context={}, agreement=None, kind=None,
                                    markdown=COPYRIGHT)
    facts = booktext.copyright_facts([dict(ocr_only, role="copyright")])
    assert facts["isbns"] == [] and facts["unchecked_isbns"][0]["isbn13"] == OXFORD_13      # shown, never used as evidence


def test_attach_search_read_reimport_merge_and_delete(conn, book):
    result = booktext.attach(conn, book, booktext.from_json(ocrmd_json()))
    assert result == {"book_id": book, "text_id": result["text_id"], "document": "mansfield", "pages": 7, "chapters": 2,
                      "printed_isbns": [OXFORD_13]}
    inside = booktext.contents(conn, book)
    doc = inside["documents"][0]
    assert doc["statuses"] == {"verified": 5, "flagged": 1, "illegible": 1} and len(doc["chapters"]) == 3
    assert doc["facts"]["isbns"][0]["isbn13"] == OXFORD_13

    hits = booktext.search_inside(conn, "huntingdon captivate")
    assert hits["total"] == 1 and hits["items"][0]["sequence"] == 4 and hits["items"][0]["chapter"] == "Chapter I"
    assert f"{booktext.SNIPPET_OPEN}Huntingdon{booktext.SNIPPET_CLOSE}" in hits["items"][0]["snippet"]
    assert booktext.search_inside(conn, "Price", book_id=book)["items"][0]["sequence"] == 5   # found by the model's reading
    assert booktext.search_inside(conn, "ocrmd")["total"] == 0                                # ocrmd's marks are not text
    assert booktext.search_inside(conn, "theatricals Huntingdon", any_word=True)["total"] == 2

    run = booktext.read_pages(conn, book, chapter=1)
    assert [p["sequence"] for p in run["items"]] == [4, 5] and run["more_from"] is None
    assert booktext.read_pages(conn, book, start=1, limit=2)["more_from"] == 3

    booktext.attach(conn, book, booktext.from_json(ocrmd_json()))                            # again: replaced, not doubled
    assert conn.execute("SELECT COUNT(*) FROM book_pages").fetchone()[0] == 7
    assert booktext.search_inside(conn, "huntingdon")["total"] == 1
    events = [r["kind"] for r in conn.execute("SELECT kind FROM events WHERE book_id = ?", (book,))]
    assert events.count("book.text_imported") == 2

    other = catalog.add_book(conn, title="Mansfield Park", authors=["Austen, Jane"])
    catalog.merge_books(conn, other, book)                                                   # the text moves with the book
    assert booktext.contents(conn, other)["pages"] == 7
    catalog.delete_book(conn, other)                                                         # and goes with it
    assert conn.execute("SELECT COUNT(*) FROM book_pages").fetchone()[0] == 0
    assert booktext.search_inside(conn, "huntingdon")["total"] == 0


def test_resolve_book_by_isbn_by_title_or_asks(conn, book):
    doc = booktext.from_json(ocrmd_json())
    assert booktext.resolve_book(conn, doc) == book                       # title and author leave no doubt
    with_isbn = catalog.add_book(conn, title="Emma", authors=["Jane Austen"], isbn="9780141439587")
    assert booktext.resolve_book(conn, booktext.from_json(ocrmd_json("emma", isbn="0141439580", title="Emma"))) == with_isbn
    catalog.add_book(conn, title="Mansfield Park", authors=["Jane Austen"])                # now two copies of the title
    with pytest.raises(booktext.BookTextError) as err:
        booktext.resolve_book(conn, booktext.from_json(ocrmd_json("another")))
    assert len(err.value.candidates) == 2
    booktext.attach(conn, book, doc)
    assert booktext.resolve_book(conn, doc) == book                       # an earlier import of the document decides
    with pytest.raises(booktext.BookTextError, match="not a valid ISBN"):
        booktext.resolve_book(conn, doc, isbn="12345")


def test_a_printed_isbn_makes_the_edition_probable_but_never_the_books_isbn(conn, book, mirror_file):
    mirror = Mirror(mirror_file)
    try:
        assert editions.enrich_book(conn, mirror, book).get("editions") is None            # no card, no pages: nothing to rank on
        booktext.attach(conn, book, booktext.from_json(ocrmd_json()))
        changed = editions.enrich_book(conn, mirror, book)
    finally:
        mirror.close()
    assert changed["probable_edition"] == "openlibrary:/books/OL101M" and changed["probable_isbn"] == OXFORD_13
    top = editions.editions_of(conn, book)[0]
    assert top["probable"] and f"ISBN {OXFORD_13} is printed in the copy" in top["evidence"]
    assert any("named on the copy's copyright page" in e for e in top["evidence"])
    assert catalog.get_book(conn, book)["isbn13"] is None                                  # a person confirms it


def test_publisher_printed_reads_the_house_not_house_words():
    assert editions.publisher_printed(COPYRIGHT, ["Oxford University Press"]) == 1.0
    assert editions.publisher_printed(COPYRIGHT, ["Penguin Books"]) == 0.0
    assert editions.publisher_printed("Published by Penguin Books Ltd", ["Penguin Classics"]) >= 0.85


@pytest.fixture()
def client(conn, settings, book, mirror_file, make_lookup):
    lookup = make_lookup(openlibrary_mirror=mirror_file)
    with TestClient(create_app(replace(settings, openlibrary_mirror=mirror_file), conn=conn, lookup=lookup)) as c:
        yield c


def test_api_import_contents_pages_and_search_inside(client, book):
    upload = client.post(f"/api/v1/books/{book}/text",
                         files={"export": ("mansfield.jsonl", ocrmd_jsonl().encode(), "application/json")})
    assert upload.status_code == 201, upload.text
    body = upload.json()
    assert body["book_id"] == str(book) and body["pages"] == 7 and body["probable_isbn"] == OXFORD_13
    text = client.get(f"/api/v1/books/{book}/text").json()
    assert text["documents"][0]["text_id"].isdigit() and text["documents"][0]["chapters"][1]["title"] == "Chapter I"
    pages = client.get(f"/api/v1/books/{book}/pages", params={"chapter": 2}).json()
    assert [p["sequence"] for p in pages["items"]] == [6, 7]
    found = client.get("/api/v1/search/inside", params={"q": "seven thousand"}).json()
    assert found["total"] == 1 and found["items"][0]["book_id"] == str(book)
    assert client.get("/api/v1/search/inside", params={"q": "seven", "book": "999"}).status_code == 404
    bad = client.post(f"/api/v1/books/{book}/text", files={"export": ("x.json", b'{"nope": 1}', "application/json")})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "text.invalid"
    assert client.delete(f"/api/v1/books/{book}/text/mansfield").status_code == 204
    assert client.get(f"/api/v1/books/{book}/text").json()["documents"] == []


def envelope(seq: int, text: str, *, status: str = "verified", slug: str = "mansfield-phone", options: dict | None = None,
             title: str | None = "Mansfield Park", kind: str = "page") -> dict:
    return {"ocrmd": 1, "kind": kind, "text": text, "options": options or {},
            "provenance": {"tool": "ocrmd", "envelope": 1, "document": slug, "page": seq, "page_id": f"sha{seq}", "page_label": "iv",
                           "status": status, "agreement": 0.95, "flagged_spans": 0, "image_url": "http://127.0.0.1:8765/x"},
            "document": {"slug": slug, "title": title, "author": ["Jane Austen"], "isbn": None, "tags": []}}


def test_ocrmd_destination_files_pages_under_a_book(client, conn, book):
    desc = client.get("/api/v1/integrations/ocrmd").json()
    assert desc["ocrmd_sink"] == 1 and desc["accepts"] == ["page"] and {o["key"] for o in desc["options"]} == {"book", "isbn"}

    sent = client.post("/api/v1/integrations/ocrmd", json=envelope(2, COPYRIGHT, options={"book": book}))
    assert sent.status_code == 200, sent.text
    reply = sent.json()
    assert reply["items"][0]["status"] == "added" and "copyright page" in reply["items"][0]["detail"]
    assert OXFORD_13 in reply["items"][0]["detail"] and reply["warnings"] == []
    assert client.post("/api/v1/integrations/ocrmd", json=envelope(2, COPYRIGHT)).json()["items"][0]["status"] == "unchanged"
    assert catalog.get_book(conn, book)["isbn13"] is None
    assert editions.editions_of(conn, book)[0]["isbn13"] == OXFORD_13                   # re-ranked on the copyright page

    unverified = client.post("/api/v1/integrations/ocrmd", json=envelope(3, "CONTENTS", status="unverified")).json()
    assert unverified["items"][0]["status"] == "added" and "unverified" in unverified["warnings"][0]
    nobody = client.post("/api/v1/integrations/ocrmd", json=envelope(1, "text", slug="loose-page", title=None))
    assert nobody.status_code == 422 and "say which book" in nobody.json()["error"]["message"]
    region = client.post("/api/v1/integrations/ocrmd", json=envelope(1, "text", kind="region", options={"book": book}))
    assert region.status_code == 422


def test_page_embeddings_search_by_meaning_and_ask_with_passages(conn, settings, book):
    booktext.attach(conn, book, booktext.from_json(ocrmd_json()))
    fake = FakeOllama()
    ollama = ai.Ollama(replace(settings, ollama_url="http://ollama.test"),
                       client=httpx.Client(transport=httpx.MockTransport(fake.handler), base_url="http://ollama.test"))
    done = ai.embed_pages(conn, ollama)
    assert done == {"embedded": 6, "pages": 7}                                        # the illegible page is not embedded
    assert ai.embed_pages(conn, ollama)["embedded"] == 0                              # unchanged pages are not embedded again
    near = ai.semantic_inside(conn, ollama, "captivate Bertram Huntingdon thousand pounds", limit=3)
    assert near[0]["sequence"] == 4 and near[0]["book_id"] == book and "Huntingdon" in near[0]["excerpt"]
    assert ai.semantic_inside(conn, ollama, "theatricals", book_id=book + 1) == []
    answer = ai.ask(conn, ollama, "Who captivated Sir Thomas Bertram?")
    assert [b["id"] for b in answer["books"]] == [book]
    assert answer["passages"] and answer["passages"][0]["book_id"] == book
    assert "from its pages (p. 1, Chapter I)" in fake_context(fake, ollama, conn)


def fake_context(fake: FakeOllama, ollama: ai.Ollama, conn) -> str:
    """The prompt Ask sends, captured by asking again through a recording transport."""
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat":
            seen.append(json.loads(request.content)["messages"][1]["content"])
        return fake.handler(request)

    ollama.client = httpx.Client(transport=httpx.MockTransport(record), base_url="http://ollama.test")
    ai.ask(conn, ollama, "Who captivated Sir Thomas Bertram?")
    return seen[0]


def test_mcp_tools_reach_inside_the_books(tmp_path, book, conn):
    path = tmp_path / "shop.db"
    shop = connect(path)
    shop_book = catalog.add_book(shop, title="Mansfield Park", authors=["Jane Austen"])
    booktext.attach(shop, shop_book, booktext.from_json(ocrmd_json()))
    shop.close()
    from bookstore.config import Settings

    tools = Tools(Settings(db_path=path))
    hits = tools.search_inside_books("Northampton")
    assert {h["sequence"] for h in hits} == {4, 5} and all("«Northampton»" in h["snippet"] for h in hits)
    contents = tools.book_contents(shop_book)
    assert contents["documents"][0]["facts"]["isbns"][0]["isbn13"] == OXFORD_13
    assert len(tools.read_book_pages(shop_book, start=1, end=99)["items"]) == 7
    with pytest.raises(ValueError, match="no book"):
        tools.book_contents(999)
    assert "Scanned inside: 7 pages of 1 books" in tools.about()


def test_cli_text_import_show_read_and_search(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    db = str(tmp_path / "shop.db")
    shop = connect(db)
    book_id = catalog.add_book(shop, title="Mansfield Park", authors=["Jane Austen"])
    shop.close()
    root = tmp_path / "ocrmd"
    (root / "export" / "mansfield").mkdir(parents=True)
    (root / "export" / "mansfield" / "mansfield.json").write_text(json.dumps(ocrmd_json()))

    def run(*args, env=None):
        return runner.invoke(cli_app, ["--db", db, "--offline", *args], env=env)

    assert "BOOKSTORE_OCRMD_ROOT" in run("text", "import", "--doc", "mansfield").output
    imported = run("text", "import", "--doc", "mansfield", env={"BOOKSTORE_OCRMD_ROOT": str(root)})
    assert imported.exit_code == 0, imported.output
    assert f"attached 7 page(s) of 'mansfield' to book {book_id}" in imported.output and OXFORD_13 in imported.output
    shown = run("text", "show", str(book_id))
    assert "Chapter I" in shown.output and "70-123456" in shown.output and "2 flagged" not in shown.output
    assert re.search(r"1 flagged", shown.output)
    assert "Northampton" in run("text", "read", str(book_id), "--chapter", "1").output
    assert "[Huntingdon]" in run("text", "search", "huntingdon").output
    assert "inside: 7 page(s)" in run("show", str(book_id)).output
    refused = run("text", "import", str(root / "export" / "mansfield" / "mansfield.json"), "--isbn", "123")
    assert refused.exit_code == 1 and "not a valid ISBN" in refused.output
