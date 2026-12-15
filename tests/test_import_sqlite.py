"""The one-way import of a shop's SQLite file (the 0.1 app's schema 8) into Postgres: every table with its ids,
sales as orders, odd data reported rather than fatal, and the refusals that keep a cutover safe."""

from __future__ import annotations

import io
import json
import random
import string
from datetime import UTC, datetime, timedelta

import pytest
from django.contrib.postgres.search import SearchQuery
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone

from bookstore.catalog import services as catalog
from bookstore.catalog.models import Author, Book, BookAuthor, BookEdition, BookEmbedding, Collection, Subject, Tag
from bookstore.core.audit import log_event
from bookstore.core.models import AuditEvent
from bookstore.core.sqlite_import import ImportAborted, ImportRefused, import_sqlite
from bookstore.enrich.models import LookupCache
from bookstore.intake.models import Scan, ScanRematch
from bookstore.inventory import services as inventory
from bookstore.inventory.models import Copy, Location
from bookstore.library.models import BookChapter, BookPage, BookText, PageEmbedding
from bookstore.market.models import BookRarity, BookValue, MarketIsbn, MarketQuote
from bookstore.sales.models import Order, OrderLine, Payment, Refund
from bookstore.sales.services import quick_sale

from .fixtures_importer import blob, fill_shop, insert, old_database, shop_file


@pytest.fixture
def shop(tmp_path):
    """The path of a small, clean old-schema shop."""
    return shop_file(tmp_path / "bookstore.db")


@pytest.fixture
def awkward(tmp_path):
    """The clean shop plus the odd data a real file collects; returns the open connection's path."""
    path = tmp_path / "awkward.db"
    conn = old_database(path)
    fill_shop(conn)
    return path, conn


def hits(words: str) -> set[int]:
    return set(Book.objects.filter(search_vector=SearchQuery(words, config=catalog.SEARCH_CONFIG)).values_list("id", flat=True))


def problem(report, table: str, column: str | None, words: str):
    found = [p for p in report.problems if p.table == table and p.column == column and words in p.message]
    assert found, f"no problem in {table}.{column} like {words!r}: {[str(p) for p in report.problems]}"
    return found[0]


def test_every_table_arrives_with_its_ids(shop):
    report = import_sqlite(shop)
    assert report.ok and report.committed and not report.problems, report.text()
    assert all(c.ok for c in report.checks) and {c.table for c in report.checks} >= {"books", "events", "orders", "book_pages"}

    # the catalog, ids kept (gaps and all), '' read as NULL, dates aware UTC, flags as booleans
    assert set(Book.objects.values_list("id", flat=True)) == {1, 2, 7, 9}
    emma = Book.objects.get(id=1)
    assert (emma.title, emma.isbn13, emma.subtitle, emma.verified, emma.edition_count) == ("Emma", "9780141439587", None, True, 1100)
    assert emma.created_at == datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert Book.objects.get(id=2).created_at == datetime(2024, 1, 3, 10, tzinfo=UTC) and Book.objects.get(id=2).verified is False
    assert Book.objects.get(id=7).created_at == datetime(2024, 1, 4, tzinfo=UTC)
    assert dict(Author.objects.values_list("id", "name")) == {1: "Jane Austen", 2: "Virginia Woolf", 3: "George Eliot", 6: "Herman Melville"}
    assert set(BookAuthor.objects.values_list("book_id", "author_id")) == {(1, 1), (2, 2), (7, 3), (9, 6)}
    assert set(Subject.objects.values_list("id", flat=True)) == {1, 2, 3}
    assert sorted(Tag.objects.values_list("book_id", "tag")) == [(1, "signed"), (7, "book club"), (9, "sea stories")]
    staff = Collection.objects.get(id=1)
    assert staff.name == "Staff Picks" and staff.public and set(staff.books.values_list("id", flat=True)) == {1, 9}

    # stock: SKUs, shelves and their tree, the new buyer-facing columns at their defaults
    assert Location.objects.get(id=2).parent_id == 1 and Location.objects.get(id=5).parent_id is None
    first = Copy.objects.get(id=1)
    assert (first.sku, first.condition, first.status, first.location_id, first.price_cents, first.notes) == (
        "000001-01", "very_good", "sold", 2, 450, None)
    assert first.sold_at == datetime(2024, 3, 5, 15, tzinfo=UTC) and first.updated_at == first.sold_at
    assert (first.first_edition, first.signed, first.condition_notes, first.hold_order_id) == (False, False, None, None)
    assert Copy.objects.get(id=6).status == "reserved" and Copy.objects.get(id=5).location_id is None

    # the trail as it was; a sale's events name the order that kept the sale's id
    assert list(AuditEvent.objects.exclude(kind="import.sqlite").order_by("id").values_list("id", flat=True)) == [1, 2, 3, 5, 8, 9]
    sold = AuditEvent.objects.get(id=3)
    assert sold.detail == {"price_cents": 450, "sale_id": 1} and sold.order_id == 1 and sold.actor is None
    assert AuditEvent.objects.get(id=5).order_id == 2 and AuditEvent.objects.get(id=8).detail is None
    assert AuditEvent.objects.get(id=9).detail is None
    summary = AuditEvent.objects.get(kind="import.sqlite")
    assert summary.id == 10 and summary.detail["rows"]["books"] == 4 and summary.detail["file"] == "bookstore.db"

    # intake: JSON text as JSON, a JSON string stays a string
    card = Scan.objects.get(id=1)
    assert card.raw == {"card": {"title": "EMMA"}} and card.parsed["title"] == "Emma" and card.candidates[0]["score"] == 0.97
    assert card.resolution == "auto" and card.note is None and card.resolved_at == emma.created_at
    assert Scan.objects.get(id=2).raw == "9780141439587" and Scan.objects.get(id=3).source_ref is None
    assert ScanRematch.objects.get(id=1).reading == {"title": "Emma"}
    assert LookupCache.objects.get(key="openlibrary:isbn:9780141439587").payload == {"title": "Emma"}

    # enrichment, embeddings (float32 blobs as vectors), text from inside the books
    edition = BookEdition.objects.get(book_id=1)
    assert edition.evidence == {"publisher": "match"} and edition.probable is True and edition.confirmed is False
    assert list(BookEmbedding.objects.get(book_id=1).vector) == [0.5, 0.5, 0.5, 0.5]
    assert list(BookEmbedding.objects.get(book_id=2).vector) == [0.25, -0.5, 0.125]
    text = BookText.objects.get(id=1)
    assert text.meta == {"pages": 2} and text.facts == {"isbn": "9780141439587"}
    assert BookPage.objects.get(id=1).body == "Emma Woodhouse, handsome, clever, and rich"
    assert set(BookPage.objects.filter(search_vector=SearchQuery("comfortable", config="english")).values_list("id", flat=True)) == {2}
    assert BookChapter.objects.get(text_id=1).words == 11
    assert [round(x, 6) for x in PageEmbedding.objects.get(page_id=1).vector] == [0.6, 0.8]

    # the market: the total is the database's own sum, never written
    assert MarketQuote.objects.get(id=1).raw == {"price": "4.50"} and MarketQuote.objects.get(id=1).found is True
    assert MarketQuote.objects.get(id=2).book_id == 2 and MarketQuote.objects.get(id=2).isbn13 is None
    assert MarketIsbn.objects.get(book_id=1).relation == "self"
    value = BookValue.objects.get(book_id=1)
    assert (value.value_cents, value.base_cents, value.total_cents, value.detail) == (450, 1984, 2434, {"n": 3})
    assert BookRarity.objects.get(book_id=9).signals == ["few editions"]


def test_search_vectors_are_built(shop):
    import_sqlite(shop)
    assert hits("austen") == {1} and hits("woolf") == {2} and hits("hogarth") == {2}
    assert hits("sea") == {9} and hits("whaling") == {9} and hits("9780141439587") == {1}


def test_sales_become_orders(shop):
    import_sqlite(shop)
    orders = {o.id: o for o in Order.objects.all()}
    assert {i: o.number for i, o in orders.items()} == {1: "S-000001", 2: "W-000002", 3: "S-000003", 4: "E-000004", 5: "O-000005"}
    till = orders[1]
    assert (till.channel, till.status, till.fulfilment, till.payment_status, till.subtotal_cents, till.total_cents) == (
        "store", "fulfilled", "carry_out", "paid", 450, 450)
    assert till.placed_at == till.paid_at == till.fulfilled_at == till.created_at == datetime(2024, 3, 5, 15, tzinfo=UTC)
    assert till.channel_data == {"imported_from": "sqlite", "sale_id": 1} and not till.needs_attention
    line = OrderLine.objects.get(id=1)
    assert (line.order_id, line.copy_id, line.book_id, line.sku, line.title, line.price_cents, line.cost_cents, line.active) == (
        1, 1, 1, "000001-01", "Emma", 450, 100, True)
    pay = Payment.objects.get(order_id=1)
    assert (pay.method, pay.amount_cents, pay.reference, pay.received_at) == ("other", 450, "legacy-sale-1", till.placed_at)

    # the returned web sale: line inactive, refunded the way it was paid
    web = orders[2]
    assert web.payment_status == "refunded" and web.total_cents == 1200 and web.updated_at == datetime(2024, 3, 8, 10, tzinfo=UTC)
    back = OrderLine.objects.get(id=2)
    assert back.active is False and back.returned_at == datetime(2024, 3, 8, 10, tzinfo=UTC) and back.refund_cents == 1200
    refund = Refund.objects.get(order_id=2)
    assert (refund.amount_cents, refund.method, refund.line_ids, refund.reason) == (1200, "stripe", [2], "returned")
    assert Payment.objects.get(order_id=2).method == "stripe"

    # a free copy: no payment, nothing owed; a marketplace sale paid through it; an unknown channel kept
    assert not Payment.objects.filter(order_id=3).exists() and orders[3].payment_status == "paid" and orders[3].total_cents == 0
    assert Payment.objects.get(order_id=4).method == "ebay" and orders[4].channel == "ebay"
    assert orders[5].channel == "other" and orders[5].channel_data["channel"] == "Etsy" and Payment.objects.get(order_id=5).method == "other"
    assert Payment.objects.count() == 4 and Refund.objects.count() == 1


def test_a_copy_sold_twice_keeps_the_latest_sale_active(awkward):
    path, conn = awkward
    insert(conn, "sales", dict(id=6, copy_id=1, book_id=1, price_cents=500, channel="store", sold_at="2024-04-01T10:00:00Z"))
    conn.commit()
    report = import_sqlite(path)
    assert report.ok   # every row arrived; the conflict is a warning
    assert OrderLine.objects.get(id=6).active is True and OrderLine.objects.get(id=1).active is False
    assert OrderLine.objects.get(id=1).returned_at is None
    older = Order.objects.get(id=1)
    assert older.needs_attention and "sale 6" in older.attention_reason and older.payment_status == "paid"
    assert problem(report, "sales", "copy_id", "sold again").keys == ["1 (copy 1)"]


def test_new_rows_take_ids_past_the_imported_ones(shop):
    with connection.cursor() as cur:   # as in a fresh database: earlier tests' inserts have moved these on (sequences outlive a rollback)
        for table in ("books", "copies", "orders", "events"):
            cur.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), 1, false)", [table])
    report = import_sqlite(shop)
    assert report.sequences >= 4
    book = catalog.add_book(title="Persuasion", authors=["Jane Austen", "Anne Elliot"])
    assert book > 9
    assert Author.objects.get(name="Anne Elliot").id > 6
    copy = inventory.receive(book, price_cents=700, location="Fiction/British/Austen")[0]
    assert copy["id"] > 8 and Location.objects.get(path="Fiction/British/Austen").id > 5
    order = quick_sale(copy["sku"])
    assert order.id > 5 and order.number not in {"S-000001", "W-000002", "S-000003", "E-000004", "O-000005"}
    assert OrderLine.objects.get(order=order).id > 5 and Payment.objects.get(order=order).id > 4
    assert log_event("test.event") > 10
    assert Scan.objects.create(source="isbn", parsed={}).id > 3


def test_dry_run_leaves_nothing(shop):
    report = import_sqlite(shop, dry_run=True)
    assert report.dry_run and not report.committed and report.ok and report.sequences == 0
    assert next(c for c in report.checks if c.table == "books").imported == 4   # it did read and insert them, then rolled back
    for model in (Book, Author, Copy, Order, OrderLine, AuditEvent, Scan, BookEmbedding, BookPage, MarketQuote, BookValue):
        assert not model.objects.exists(), model


def test_refuses_a_target_that_holds_shop_data_unless_told_to_replace_it(shop):
    mine = catalog.add_book(title="A book typed in before the import")
    with pytest.raises(ImportRefused, match=r"already holds shop data: books \(1\).*--replace"):
        import_sqlite(shop)
    assert Book.objects.filter(id=mine).exists()

    report = import_sqlite(shop, replace=True)
    assert report.ok and {"books", "events", "copies", "orders", "shipments"} <= set(report.emptied)
    assert set(Book.objects.values_list("id", flat=True)) == {1, 2, 7, 9}
    assert AuditEvent.objects.exclude(kind="import.sqlite").count() == 6   # the trail is the file's; the typed-in book's event went with it
    assert "Emptied first (--replace)" in report.text()


def test_refuses_an_older_schema_and_says_how_to_upgrade(tmp_path):
    old_database(tmp_path / "seven.db", version=7).close()
    with pytest.raises(ImportRefused, match=r"schema 7.*reads schema 8.*bookstore --db .*seven\.db init"):
        import_sqlite(tmp_path / "seven.db")
    assert not Book.objects.exists()


def test_refuses_what_is_not_a_shop_database(tmp_path):
    with pytest.raises(ImportRefused, match="no SQLite database"):
        import_sqlite(tmp_path / "missing.db")
    (tmp_path / "notes.db").write_text("not a database, just words\n" * 100)
    with pytest.raises(ImportRefused, match="not a readable SQLite database"):
        import_sqlite(tmp_path / "notes.db")
    newer = old_database(tmp_path / "newer.db")
    newer.execute("PRAGMA user_version = 9")
    newer.close()
    with pytest.raises(ImportRefused, match="newer than this importer"):
        import_sqlite(tmp_path / "newer.db")


def test_the_source_file_is_only_read(shop):
    before = shop.read_bytes()
    import_sqlite(shop)
    assert shop.read_bytes() == before


def test_odd_data_is_fixed_or_left_out_and_reported(awkward):
    path, conn = awkward
    # values SQLite let in: NUL in text, words in a number column, a date that is not one, bytes that are not UTF-8, too long for the column
    conn.execute("UPDATE books SET description = ?, published_year = 'c. 1871', pages = 'n/a' WHERE id = 7", ("A study\x00 of provincial life",))
    conn.execute("UPDATE books SET language = 'English, with passages in French and Latin' WHERE id = 2")
    conn.execute("UPDATE books SET publisher = CAST(X'48756D70687265792046FF7264' AS TEXT) WHERE id = 9")
    conn.execute("UPDATE copies SET acquired_at = 'last Tuesday', price_cents = -50 WHERE id = 2")
    # JSON that is not JSON, NaN, an escaped NUL; '' in a JSON column that has a default
    conn.execute("UPDATE scans SET raw = 'EMMA by J. Austen' WHERE id = 1")
    conn.execute("""UPDATE market_quotes SET raw = '{"price": NaN}' WHERE id = 1""")
    conn.execute("""UPDATE events SET detail = '{"note": "a\\u0000b"}' WHERE id = 8""")
    conn.execute("UPDATE book_texts SET meta = '' WHERE id = 1")
    # names the old NOCASE kept apart that Postgres folds together, and the links that then meet
    insert(conn, "books", dict(id=11, title="Nana", sort_title="nana", source="card", verified=0, created_at="2024-01-05", updated_at="2024-01-05"))
    insert(conn, "authors", dict(id=4, name="Émile Zola", sort_name="Zola, Émile"), dict(id=5, name="émile zola", sort_name="zola, émile"))
    insert(conn, "book_authors", dict(book_id=11, author_id=4, position=0), dict(book_id=11, author_id=5, position=1),
           dict(book_id=2, author_id=5, position=1))
    insert(conn, "tags", dict(book_id=2, tag="Ünïcode"), dict(book_id=2, tag="ünïcode"))
    # rows pointing at what is gone (the old app ran with foreign keys on; a file can still hold these)
    insert(conn, "book_authors", dict(book_id=1, author_id=99, position=1))
    insert(conn, "locations", dict(id=6, path="Cellar", name="Cellar", parent_id=99, created_at="2024-01-01T00:00:00Z"))
    insert(conn, "market_quotes", dict(id=3, source="ebay", book_id=404, found=0, raw="{}", fetched_at="2024-01-01T00:00:00Z"))
    insert(conn, "book_embeddings", dict(book_id=7, model="m", dims=4, vector=b"\x00\x01\x02", text_hash="x", embedded_at="2024-01-01T00:00:00Z"))
    insert(conn, "book_embeddings", dict(book_id=9, model="m", dims=1, vector=blob([float("nan")]), text_hash="x", embedded_at="2024-01-01T00:00:00Z"))
    # a row the shop can rebuild that cannot be read: left out, not fatal
    insert(conn, "book_editions", dict(book_id=9, edition_key="/books/OL9M", rank="first", score=0.5, resolved_at="2024-01-01T00:00:00Z"))
    conn.commit()

    report = import_sqlite(path)
    assert report.committed and not report.errors
    assert {c.table for c in report.mismatches} == {"authors", "book_authors", "book_editions", "book_embeddings", "market_quotes", "tags"}
    assert problem(report, "book_editions", "rank", "not a whole number; row left out").keys == ["9//books/OL9M"]

    middlemarch = Book.objects.get(id=7)
    assert middlemarch.description == "A study of provincial life" and middlemarch.published_year is None and middlemarch.pages is None
    problem(report, "books", "description", "NUL characters removed")
    assert problem(report, "books", "published_year", "text that is not a whole number").keys == ["7"]
    problem(report, "books", "pages", "text that is not a whole number")
    assert Book.objects.get(id=2).language == "English, with passag"
    problem(report, "books", "language", "cut to fit")
    assert Book.objects.get(id=9).publisher == "Humphrey F�rd"
    problem(report, "books", None, "not valid UTF-8")
    second = Copy.objects.get(id=2)
    assert second.price_cents is None and timezone.now() - second.acquired_at < timedelta(minutes=5)   # the time of the import
    problem(report, "copies", "acquired_at", "not a date and time")
    problem(report, "copies", "price_cents", "negative")

    assert Scan.objects.get(id=1).raw == "EMMA by J. Austen"
    problem(report, "scans", "raw", "not JSON")
    assert MarketQuote.objects.get(id=1).raw == {"price": None}
    problem(report, "market_quotes", "raw", "NaN or Infinity")
    assert AuditEvent.objects.get(id=8).detail == {"note": "ab"}
    problem(report, "events", "detail", "NUL characters")
    assert BookText.objects.get(id=1).meta == {}

    assert Author.objects.filter(name__iexact="émile zola").count() == 1 and not Author.objects.filter(id=5).exists()
    assert problem(report, "authors", "name", "merged").keys == ["5->4"]
    assert set(BookAuthor.objects.filter(book_id__in=(2, 11)).values_list("book_id", "author_id")) == {(2, 2), (2, 4), (11, 4)}
    problem(report, "book_authors", None, "the same link twice")
    problem(report, "book_authors", "author_id", "missing authors row; row left out")
    assert Tag.objects.filter(book_id=2).count() == 1
    problem(report, "tags", "tag", "the same tag twice")
    assert Location.objects.get(id=6).parent_id is None
    problem(report, "locations", "parent_id", "missing locations row; cleared")
    problem(report, "market_quotes", None, "neither an ISBN nor a book")
    assert set(BookEmbedding.objects.values_list("book_id", flat=True)) == {1, 2}
    problem(report, "book_embeddings", "vector", "size does not match")
    problem(report, "book_embeddings", "vector", "NaN or infinity")
    assert hits("zola") == {2, 11}


def test_what_the_shop_could_lose_unseen_rolls_everything_back(awkward):
    path, conn = awkward
    insert(conn, "copies", dict(id=40, book_id=404, sku="000404-01", acquired_at="2024-01-01T00:00:00Z"))
    insert(conn, "sales", dict(id=40, copy_id=999, book_id=1, price_cents=100, sold_at="2024-01-01T00:00:00Z"),
           dict(id=41, copy_id=2, book_id=1, price_cents=-100, sold_at="2024-01-01T00:00:00Z"))
    insert(conn, "copies", dict(id=41, book_id=1, sku="x" * 41, acquired_at="2024-01-01T00:00:00Z"))
    conn.commit()
    with pytest.raises(ImportAborted) as caught:
        import_sqlite(path)
    report = caught.value.report
    assert not report.committed and {(p.table, p.column) for p in report.errors} >= {
        ("copies", "book_id"), ("sales", "copy_id"), ("sales", "price_cents"), ("copies", "sku")}
    assert "rolled back" in report.text()
    for model in (Book, Copy, Order, AuditEvent, Author):
        assert not model.objects.exists(), model


def test_text_too_big_to_index_is_imported_and_reported(awkward):
    path, conn = awkward
    rng = random.Random(1984)
    huge = " ".join("".join(rng.choices(string.ascii_lowercase, k=9)) for _ in range(150_000))   # ~1.5 MB of distinct words
    conn.execute("UPDATE books SET description = ? WHERE id = 9", (huge,))
    insert(conn, "book_pages", dict(id=3, text_id=1, sequence=3, text=huge))
    conn.commit()
    report = import_sqlite(path)
    assert report.committed and not report.errors
    assert len(Book.objects.get(id=9).description) == len(huge)   # the text itself arrives whole
    problem(report, "books", "search_vector", "no search vector")
    assert hits("austen") == {1} and not hits("whaling")   # the others are indexed; this one waits for a shorter description
    problem(report, "book_pages", None, "refused by the database")
    assert {c.table for c in report.mismatches} == {"book_pages", "books (search vector)"}


def test_the_command_reports_and_sets_its_exit_status(shop, awkward, tmp_path):
    out, err = io.StringIO(), io.StringIO()
    call_command("import_sqlite", str(shop), "--dry-run", "--json", stdout=out, stderr=err)
    data = json.loads(out.getvalue())
    assert data["ok"] and data["dry_run"] and not data["committed"] and err.getvalue() == ""
    assert {c["table"]: c["imported"] for c in data["checks"]}["books"] == 4

    out = io.StringIO()
    call_command("import_sqlite", str(shop), stdout=out, stderr=io.StringIO())
    assert "imported" in out.getvalue().splitlines()[0] and "No problems found." in out.getvalue()

    with pytest.raises(CommandError, match="already holds shop data") as refused:
        call_command("import_sqlite", str(shop), stdout=io.StringIO(), stderr=io.StringIO())
    assert refused.value.returncode == 2

    path, conn = awkward
    insert(conn, "book_authors", dict(book_id=1, author_id=99, position=1))
    conn.commit()
    with pytest.raises(CommandError, match="count\\(s\\) do not match") as mismatched:
        call_command("import_sqlite", str(path), "--replace", stdout=io.StringIO(), stderr=io.StringIO())
    assert mismatched.value.returncode == 1 and Book.objects.count() == 4   # committed; the report lists the row left out

    old_database(tmp_path / "seven.db", version=7).close()
    with pytest.raises(CommandError, match="schema 7") as old:
        call_command("import_sqlite", str(tmp_path / "seven.db"), stdout=io.StringIO(), stderr=io.StringIO())
    assert old.value.returncode == 2
