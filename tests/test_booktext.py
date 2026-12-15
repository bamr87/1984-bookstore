"""Text from inside the books: ocrmd's exports and destination contract, chapters, the copyright page as
edition evidence, search inside the books, page embeddings and Ask, the MCP tools and the commands.

The fixture is an ocrmd export of a copy of Mansfield Park: a title page, a copyright page printing the
Oxford edition's ISBN, a contents page, two chapters (one page with an unresolved disagreement), and an
illegible page."""

# ruff: noqa: F811 - the fixtures imported from fixtures_market are named again by the tests that use them
from __future__ import annotations

import json
import re

import pytest

from bookstore.catalog import services as catalog
from bookstore.core import isbn as isbnlib
from bookstore.core.models import AuditEvent
from bookstore.library import ai
from bookstore.library import services as booktext
from bookstore.library.models import BookChapter, BookPage, BookText, PageEmbedding
from bookstore.mcp.tools import Tools

from .fixtures_market import ai_on, edition, fake_ollama, needs, needs_command, ollama, run, search_port  # noqa: F401

pytestmark = pytest.mark.usefixtures("search_port")

OXFORD_MP = "019250015" + isbnlib.isbn10_check_digit("019250015")    # the Oxford edition of the test mirror (tests/test_mirror.py)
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


@pytest.fixture
def book() -> int:
    return catalog.add_book(title="Mansfield Park", authors=["Jane Austen"], work_key="openlibrary:/works/OL10W")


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
    with pytest.raises(booktext.BookTextError, match="sequence number out of range"):
        booktext.page_record(2**40, page_id=None, label=None, status=None, context=None, agreement=None, kind=None, markdown="x")
    assert booktext.page_record(1, page_id=None, label=None, status=None, context=None, agreement=None, kind=None,
                                markdown="nul\x00 inside")["text"] == "nul inside"     # Postgres text holds no NUL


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


def test_attach_search_read_reimport_merge_and_delete(book):
    result = booktext.attach(book, booktext.from_json(ocrmd_json()))
    assert result == {"book_id": book, "text_id": result["text_id"], "document": "mansfield", "pages": 7, "chapters": 2,
                      "printed_isbns": [OXFORD_13]}
    inside = booktext.contents(book)
    doc = inside["documents"][0]
    assert doc["statuses"] == {"verified": 5, "flagged": 1, "illegible": 1} and len(doc["chapters"]) == 3
    assert doc["facts"]["isbns"][0]["isbn13"] == OXFORD_13 and doc["title"] == "Mansfield Park"
    assert booktext.evidence(book) == ({OXFORD_13}, BookPage.objects.get(sequence=2).body)   # what edition ranking reads

    hits = booktext.search_inside("huntingdon captivate")
    assert hits["total"] == 1 and hits["items"][0]["sequence"] == 4 and hits["items"][0]["chapter"] == "Chapter I"
    assert f"{booktext.SNIPPET_OPEN}Huntingdon{booktext.SNIPPET_CLOSE}" in hits["items"][0]["snippet"]
    assert hits["items"][0]["book_id"] == book and hits["items"][0]["title"] == "Mansfield Park"
    assert booktext.search_inside("Price", book_id=book)["items"][0]["sequence"] == 5    # found by the model's reading
    assert booktext.search_inside("ocrmd")["total"] == 0                                 # ocrmd's marks are not text
    assert booktext.search_inside("theatricals Huntingdon", any_word=True)["total"] == 2
    assert booktext.search_inside("captivated")["total"] == 1                            # by the word's stem
    assert booktext.search_inside('"seven thousand pounds"')["total"] == 1               # a phrase
    assert booktext.search_inside("Northampton -Norris")["items"][0]["sequence"] == 4    # and a word left out
    assert booktext.search_inside("the and")["total"] == 0 and booktext.search_inside("  ")["total"] == 0
    first = booktext.search_inside("Northampton", limit=1)
    assert first["total"] == 2 and first["next_cursor"] == "1"
    assert len(booktext.search_inside("Northampton", limit=1, offset=1)["items"]) == 1

    run = booktext.read_pages(book, chapter=1)
    assert [p["sequence"] for p in run["items"]] == [4, 5] and run["more_from"] is None
    assert "Northampton" in run["items"][0]["text"]
    assert booktext.read_pages(book, start=1, limit=2)["more_from"] == 3
    with pytest.raises(booktext.BookTextError, match="no chapter 9"):
        booktext.read_pages(book, chapter=9)

    booktext.attach(book, booktext.from_json(ocrmd_json()))                            # again: replaced, not doubled
    assert BookPage.objects.count() == 7 and BookChapter.objects.count() == 3
    assert booktext.search_inside("huntingdon")["total"] == 1
    kinds = list(AuditEvent.objects.filter(book_id=book).values_list("kind", flat=True))
    assert kinds.count("book.text_imported") == 2

    other = catalog.add_book(title="Mansfield Park", authors=["Austen, Jane"])
    catalog.merge_books(other, book)                                                   # the text moves with the book
    assert booktext.contents(other)["pages"] == 7
    catalog.delete_book(other)                                                         # and goes with it
    assert BookPage.objects.count() == 0
    assert booktext.search_inside("huntingdon")["total"] == 0


def test_a_document_moves_to_the_book_it_is_attached_to(book):
    other = catalog.add_book(title="Mansfield Park (another copy)", authors=["Jane Austen"])
    booktext.attach(book, booktext.from_json(ocrmd_json()))
    booktext.attach(other, booktext.from_json(ocrmd_json()))
    assert BookText.objects.get().book_id == other
    assert AuditEvent.objects.filter(kind="book.text_imported", book_id=other).get().detail["moved_from"] == book
    booktext.detach(other, "mansfield")
    assert BookText.objects.count() == 0 and AuditEvent.objects.filter(kind="book.text_removed", book_id=other).exists()
    with pytest.raises(booktext.BookTextError, match="has no text from 'mansfield'"):
        booktext.detach(other, "mansfield")
    with pytest.raises(booktext.BookTextError, match="no book 999999"):
        booktext.attach(999999, booktext.from_json(ocrmd_json()))


def test_resolve_book_by_isbn_by_title_or_asks(book):
    doc = booktext.from_json(ocrmd_json())
    assert booktext.resolve_book(doc) == book                       # title and author leave no doubt
    with_isbn = catalog.add_book(title="Emma", authors=["Jane Austen"], isbn="9780141439587")
    assert booktext.resolve_book(booktext.from_json(ocrmd_json("emma", isbn="0141439580", title="Emma"))) == with_isbn
    catalog.add_book(title="Mansfield Park", authors=["Jane Austen"])                # now two copies of the title
    with pytest.raises(booktext.BookTextError) as err:
        booktext.resolve_book(booktext.from_json(ocrmd_json("another")))
    assert len(err.value.candidates) == 2
    booktext.attach(book, doc)
    assert booktext.resolve_book(doc) == book                       # an earlier import of the document decides
    with pytest.raises(booktext.BookTextError, match="not a valid ISBN"):
        booktext.resolve_book(doc, isbn="12345")
    edition(book, OXFORD_13, probable=True)
    assert booktext.resolve_book(booktext.from_json(ocrmd_json("oxford", isbn=OXFORD_MP))) == book   # a probable edition's ISBN
    with pytest.raises(booktext.BookTextError, match="no book 999999"):
        booktext.resolve_book(doc, book_id=999999)


@pytest.fixture
def mirror_file(tmp_path_factory):
    """The test mirror (the enrich port's), built from its tiny dumps."""
    mirror = pytest.importorskip("bookstore.enrich.mirror", reason="needs bookstore.enrich.mirror from the enrich port")
    dumps = pytest.importorskip("tests.test_mirror", reason="needs tests/test_mirror.py (write_dumps) from the enrich port")
    root = tmp_path_factory.mktemp("ol")
    mirror.build(dumps.write_dumps(root / "dumps"), root / "ol.sqlite", jobs=1, progress=lambda _: None)
    return root / "ol.sqlite"


@needs("bookstore.enrich.editions", "enrich_book", "editions_of")
def test_a_printed_isbn_makes_the_edition_probable_but_never_the_books_isbn(book, mirror_file):
    from bookstore.enrich import editions, mirror

    ol = mirror.Mirror(mirror_file)
    try:
        assert editions.enrich_book(ol, book).get("editions") is None                # no card, no pages: nothing to rank on
        booktext.attach(book, booktext.from_json(ocrmd_json()))
        changed = editions.enrich_book(ol, book)
    finally:
        ol.close()
    assert changed["probable_edition"] == "openlibrary:/books/OL101M" and changed["probable_isbn"] == OXFORD_13
    top = editions.editions_of(book)[0]
    assert top["probable"] and f"ISBN {OXFORD_13} is printed in the copy" in top["evidence"]
    assert any("named on the copy's copyright page" in e for e in top["evidence"])
    assert catalog.get_book(book)["isbn13"] is None                                  # a person confirms it


@needs("bookstore.enrich.editions", "publisher_printed")
def test_publisher_printed_reads_the_house_not_house_words():
    from bookstore.enrich import editions

    assert editions.publisher_printed(COPYRIGHT, ["Oxford University Press"]) == 1.0
    assert editions.publisher_printed(COPYRIGHT, ["Penguin Books"]) == 0.0
    assert editions.publisher_printed("Published by Penguin Books Ltd", ["Penguin Classics"]) >= 0.85


def upload(api, book_id: int, name: str, content: bytes):
    from django.core.files.uploadedfile import SimpleUploadedFile

    return api.post(f"/api/v1/books/{book_id}/text", {"export": SimpleUploadedFile(name, content, content_type="application/json")},
                    format="multipart")


def test_api_import_contents_pages_and_search_inside(api, book, monkeypatch):
    sent = upload(api, book, "mansfield.jsonl", ocrmd_jsonl().encode())
    assert sent.status_code == 201, sent.content
    body = sent.json()
    assert body["book_id"] == str(book) and body["pages"] == 7 and body["text_id"].isdigit()
    assert body["probable_isbn"] is None                                             # no mirror: the editions are not ranked again
    text = api.get(f"/api/v1/books/{book}/text").json()
    assert text["documents"][0]["text_id"].isdigit() and text["documents"][0]["chapters"][1]["title"] == "Chapter I"
    assert text["documents"][0]["imported_at"].endswith("Z")
    pages = api.get(f"/api/v1/books/{book}/pages", {"chapter": 2}).json()
    assert [p["sequence"] for p in pages["items"]] == [6, 7]
    assert api.get(f"/api/v1/books/{book}/pages", {"chapter": 9}).status_code == 404
    assert api.get(f"/api/v1/books/{book}/pages", {"limit": 21}).status_code == 422
    found = api.get("/api/v1/search/inside", {"q": "seven thousand"}).json()
    assert found["total"] == 1 and found["items"][0]["book_id"] == str(book) and found["items"][0]["page_row_id"].isdigit()
    assert api.get("/api/v1/search/inside", {"q": "seven", "book": "999999"}).status_code == 404
    assert api.get("/api/v1/search/inside", {"q": "seven", "mode": "guess"}).status_code == 422
    bad = upload(api, book, "x.json", b'{"nope": 1}')
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "text.invalid"
    assert upload(api, book, "x.json", b"\xff\xfe").json()["error"]["message"] == "the export is not UTF-8 text"
    assert api.post(f"/api/v1/books/{book}/text", {}, format="multipart").status_code == 422
    from bookstore.library import api as library_api

    monkeypatch.setattr(library_api, "MAX_EXPORT_BYTES", 100)
    too_big = upload(api, book, "mansfield.jsonl", ocrmd_jsonl().encode())
    assert too_big.status_code == 413 and too_big.json()["error"]["code"] == "text.too_large"
    assert api.delete(f"/api/v1/books/{book}/text/mansfield").status_code == 204
    assert api.get(f"/api/v1/books/{book}/text").json()["documents"] == []
    assert api.delete(f"/api/v1/books/{book}/text/mansfield").status_code == 404


def envelope(seq: int, text: str, *, status: str = "verified", slug: str = "mansfield-phone", options: dict | None = None,
             title: str | None = "Mansfield Park", kind: str = "page") -> dict:
    return {"ocrmd": 1, "kind": kind, "text": text, "options": options or {},
            "provenance": {"tool": "ocrmd", "envelope": 1, "document": slug, "page": seq, "page_id": f"sha{seq}", "page_label": "iv",
                           "status": status, "agreement": 0.95, "flagged_spans": 0, "image_url": "http://127.0.0.1:8765/x"},
            "document": {"slug": slug, "title": title, "author": ["Jane Austen"], "isbn": None, "tags": []}}


def test_ocrmd_destination_files_pages_under_a_book(api, book):
    desc = api.get("/api/v1/integrations/ocrmd").json()
    assert desc["ocrmd_sink"] == 1 and desc["accepts"] == ["page"] and {o["key"] for o in desc["options"]} == {"book", "isbn"}

    sent = api.post("/api/v1/integrations/ocrmd", envelope(2, COPYRIGHT, options={"book": book}), format="json")
    assert sent.status_code == 200, sent.content
    reply = sent.json()
    assert reply["items"][0]["status"] == "added" and "copyright page" in reply["items"][0]["detail"]
    assert OXFORD_13 in reply["items"][0]["detail"] and reply["warnings"] == [] and reply["book_id"] == str(book)
    assert reply["summary"] == f"page 2 (p. iv) added under book {book}: Mansfield Park"
    assert api.post("/api/v1/integrations/ocrmd", envelope(2, COPYRIGHT), format="json").json()["items"][0]["status"] == "unchanged"
    assert catalog.get_book(book)["isbn13"] is None
    assert BookText.objects.get().meta["tags"] == []                                  # the catalogue entry is kept whole
    assert AuditEvent.objects.filter(kind="book.text_page_received", book_id=book).get().detail["role"] == "copyright"

    unverified = api.post("/api/v1/integrations/ocrmd", envelope(3, "CONTENTS", status="unverified"), format="json").json()
    assert unverified["items"][0]["status"] == "added" and "unverified" in unverified["warnings"][0]
    better = api.post("/api/v1/integrations/ocrmd", envelope(3, "CONTENTS\n\nVolume I", status="verified"), format="json").json()
    assert better["items"][0]["status"] == "updated" and BookPage.objects.get(sequence=3).body == "CONTENTS\n\nVolume I"
    nobody = api.post("/api/v1/integrations/ocrmd", envelope(1, "text", slug="loose-page", title=None), format="json")
    assert nobody.status_code == 422 and "say which book" in nobody.json()["error"]["message"]
    region = api.post("/api/v1/integrations/ocrmd", envelope(1, "text", kind="region", options={"book": book}), format="json")
    assert region.status_code == 422
    wrong = api.post("/api/v1/integrations/ocrmd", {**envelope(1, "text"), "ocrmd": 2}, format="json")
    assert wrong.status_code == 422 and wrong.json()["error"]["details"][0]["field"] == "ocrmd"
    shapeless = api.post("/api/v1/integrations/ocrmd", {**envelope(1, "text"), "document": {"slug": "x", "author": {"a": 1}}}, format="json")
    assert shapeless.status_code == 422 and shapeless.json()["error"]["details"][0]["field"] == "document.author"


def test_the_text_api_is_staff_only(anon, book):
    assert anon.get(f"/api/v1/books/{book}/text").status_code == 401
    assert anon.post("/api/v1/integrations/ocrmd", envelope(2, COPYRIGHT), format="json").status_code == 401


@needs("bookstore.enrich.editions", "enrich_book", "editions_of")
def test_a_copyright_page_ranks_the_editions_again(api, book, mirror_file, settings):
    from bookstore.enrich.editions import editions_of

    settings.SHOP = settings.SHOP.override(openlibrary_mirror=mirror_file)
    sent = upload(api, book, "mansfield.jsonl", ocrmd_jsonl().encode())
    assert sent.json()["probable_isbn"] == OXFORD_13
    booktext.detach(book, "mansfield")
    api.post("/api/v1/integrations/ocrmd", envelope(2, COPYRIGHT, options={"book": book}), format="json")
    assert editions_of(book)[0]["isbn13"] == OXFORD_13                     # re-ranked on the copyright page


def test_page_embeddings_search_by_meaning_and_ask_with_passages(book, ollama, fake_ollama):
    booktext.attach(book, booktext.from_json(ocrmd_json()))
    done = ai.embed_pages(ollama)
    assert done == {"embedded": 6, "pages": 7}                                        # the illegible page is not embedded
    assert ai.embed_pages(ollama)["embedded"] == 0                                    # unchanged pages are not embedded again
    assert PageEmbedding.objects.filter(dims=64, model="nomic-embed-text").count() == 6
    near = ai.semantic_inside(ollama, "captivate Bertram Huntingdon thousand pounds", limit=3)
    assert near[0]["sequence"] == 4 and near[0]["book_id"] == book and "Huntingdon" in near[0]["excerpt"]
    assert near[0]["score"] > near[-1]["score"]
    assert ai.semantic_inside(ollama, "theatricals", book_id=book + 1) == []
    answer = ai.ask(ollama, "Who captivated Sir Thomas Bertram?")
    assert [b["id"] for b in answer["books"]] == [book]
    assert answer["passages"] and answer["passages"][0]["book_id"] == book
    assert "from its pages (p. 1, Chapter I)" in fake_ollama.prompts[-1]


def test_mcp_tools_reach_inside_the_books(shop_settings, book):
    booktext.attach(book, booktext.from_json(ocrmd_json()))
    tools = Tools(shop_settings)
    hits = tools.search_inside_books("Northampton")
    assert {h["sequence"] for h in hits} == {4, 5} and all("«Northampton»" in h["snippet"] for h in hits)
    contents = tools.book_contents(book)
    assert contents["documents"][0]["facts"]["isbns"][0]["isbn13"] == OXFORD_13
    assert len(tools.read_book_pages(book, start=1, end=99)["items"]) == 7
    with pytest.raises(ValueError, match="no book"):
        tools.book_contents(999999)
    with pytest.raises(ValueError, match="words or meaning"):
        tools.search_inside_books("Northampton", mode="guess")
    assert "Scanned inside: 7 pages of 1 books" in tools.about()


def test_cli_text_import_show_read_search_and_remove(run, book, tmp_path, settings):
    root = tmp_path / "ocrmd"
    (root / "export" / "mansfield").mkdir(parents=True)
    export = root / "export" / "mansfield" / "mansfield.json"
    export.write_text(json.dumps(ocrmd_json()))

    code, out = run("text", "import", "--doc", "mansfield")
    assert code == 1 and "BOOKSTORE_OCRMD_ROOT" in out
    settings.SHOP = settings.SHOP.override(ocrmd_root=root)
    code, imported = run("text", "import", "--doc", "mansfield")
    assert code == 0, imported
    assert f"attached 7 page(s) of 'mansfield' to book {book}" in imported and OXFORD_13 in imported
    code, shown = run("text", "show", str(book))
    assert "Chapter I" in shown and "70-123456" in shown and "2 flagged" not in shown
    assert re.search(r"1 flagged", shown)
    assert '"document": "mansfield"' in run("text", "show", str(book), "--json")[1]
    assert "Northampton" in run("text", "read", str(book), "--chapter", "1")[1]
    assert "[Huntingdon]" in run("text", "search", "huntingdon")[1]
    assert "nothing inside the books matches" in run("text", "search", "zeppelin")[1]
    code, refused = run("text", "import", str(export), "--isbn", "123")
    assert code == 1 and "not a valid ISBN" in refused
    code, removed = run("text", "remove", str(book), "mansfield")
    assert code == 0 and "removed 'mansfield'" in removed
    assert run("text", "remove", str(book), "mansfield")[0] == 1


@needs_command("show")
def test_cli_show_lists_the_text_inside(run, book):
    booktext.attach(book, booktext.from_json(ocrmd_json()))
    assert "inside: 7 page(s)" in run("show", str(book))[1]


def test_cli_text_search_by_meaning(run, book, ai_on):
    booktext.attach(book, booktext.from_json(ocrmd_json()))
    ai.embed_pages(ai_on)
    code, out = run("text", "search", "captivate", "Bertram", "--meaning", "--limit", "1")
    assert code == 0 and "page 4" in out
