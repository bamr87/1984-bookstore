"""The MCP tools' logic, without MCP: open what is configured, answer in plain JSON.

Imported once Django is set up (``server.main`` does that): the shop's tools read its Postgres
database through the same domain functions the app and the API use.
"""

from __future__ import annotations

import json
import re
from typing import Any

from django.apps import apps
from django.db import DatabaseError, connection
from django.db.models import Count, Q

from ..catalog import search
from ..catalog import services as catalog
from ..catalog.models import Book, BookEdition
from ..conf import Settings
from ..core import isbn as isbnlib
from ..core.errors import Unavailable
from ..library import ai
from ..library import services as booktext
from ..market import rarity
from ..market import services as market
from ..market.models import BookRarity, BookValue

INSTRUCTIONS = """Tools over a complete local copy of Open Library (every author, work, edition and ISBN) and the catalog
of 1984 Bookstore, a used bookshop whose stock was digitized from its 1978-84 typewritten inventory cards.
- Find books: search_books (title/author/words), book_by_isbn, semantic_search (by meaning).
- Go deeper: work_details, work_editions, author_works, related_works, graph_query (read-only Cypher).
- The shop: shop_search, shop_book (with its inventory card and probable editions), ask_shop.
- Inside the shop's books (pages scanned with ocrmd): search_inside_books (words or meaning), book_contents
  (chapters and the copyright page), read_book_pages (up to 10 pages at a time).
- What the shop's books are worth: book_market_value (a book's estimated retail value, the open-market prices
  behind it, and its signs of rarity), market_summary (the catalog's value, the books worth most, and the ones
  that read rare). Values are estimates from sellers' prices for a used copy; say so, and give the basis and
  confidence with the figure. Each book also carries the shop's base price (base_cents, $19.84 unless set
  otherwise): total_cents is the base plus the estimated value, and the summary adds both up. Rarity is a set of signs (no copy on offer, few editions, a seller's asking
  price), not an appraisal: give the signs. shop_search takes rarity:rare or rarity:scarce.
Work ids look like OL45883W, edition ids like OL7353617M. Quote what the tools return; do not invent books
or quotations. Text from inside a book is the publisher's: quote briefly and cite the page."""

GRAPH_SCHEMA = """(:Author {id, key, name, birth_date, death_date})-[:WROTE {position}]->(:Work {id, key, title, subtitle,
first_year, edition_count, cover_id, description, embedding})<-[:EDITION_OF]-(:Edition {id, key, title, year,
publish_date, format, pages, isbn13, isbn10, isbns, cover_id, language, lc_class, dewey})
(:Edition)-[:PUBLISHED_BY]->(:Publisher {id, name}); (:Edition)-[:IN_SERIES {number}]->(:Series {id, name})
(:Work)-[:ABOUT]->(:Subject {id, name})
(:ShopBook {id, title, authors, isbn13, published_year, publisher, value_cents, value_basis, total_cents, rarity, rarity_score})-[:IS_WORK]->(:Work)
(:ShopBook)-[:PROBABLE_EDITION {score, rank, probable, confirmed}]->(:Edition)
(:Card {id, page, publisher, list_price, cost, binding, section, code, received, counts})-[:DESCRIBES]->(:ShopBook)
(:ShopBook)-[:SHELVED_IN]->(:Section {id, name})
(:Chapter {id, book, ordinal, title, first_page, last_page, pages, words})-[:CHAPTER_OF]->(:ShopBook)
Ids are Open Library's numbers as strings: work OL66530W is (:Work {id: "66530"}); edition OL7353617M is
(:Edition {id: "7353617"}); ShopBook ids are the shop's book ids (integers).
Exact-match indexes: Author.name, Work.title, Publisher.name, Subject.name, Series.name, Edition.isbn13/isbn10.
Full-text indexes: work_titles, author_names, subject_names, publisher_names (db.index.fulltext.queryNodes).
Vector index: work_embeddings (768-d, cosine)."""

# The shop's tables the tools read, by Django app (accounts and sales hold people's details: not described).
SCHEMA_APPS = ("catalog", "inventory", "intake", "enrich", "market", "library")

WRITE_WORDS = re.compile(r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|LOAD\s+CSV|FOREACH|CALL\s+apoc\.|CALL\s+dbms\.)\b", re.I)


def _work_id(value: str | int) -> int:
    m = re.fullmatch(r"(?:/works/)?OL(\d+)W", str(value).strip()) or re.fullmatch(r"(\d+)", str(value).strip())
    if not m:
        raise ValueError(f"not a work id: {value!r} (expected like OL45883W)")
    return int(m.group(1))


def shop_schema() -> str:
    """The shop's Postgres tables the tools answer from, one line each: ``table(column, fk_column -> table, …)``."""
    lines = []
    for label in SCHEMA_APPS:
        for model in apps.get_app_config(label).get_models():
            columns = []
            for f in model._meta.concrete_fields:
                related = f.related_model._meta.db_table if f.is_relation and f.related_model is not None else None
                columns.append(f"{f.column} -> {related}" if related else f.column)
            lines.append(f"{model._meta.db_table}({', '.join(columns)})")
    return "\n".join(lines)


def read_only_session(sender: Any, connection: Any, **kwargs: Any) -> None:
    """``connection_created`` handler for the MCP server's process: every transaction on its database
    connections is read-only, so no tool can change the shop, whatever it calls."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")


class Tools:
    """The tools' logic: each part (the mirror, the graph, Ollama) is opened on first use, and a part that
    is not configured says so when a tool needs it."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._mirror: Any = None
        self._graph: Any = None
        self._ollama: ai.Ollama | None = None

    # -- the parts, each opened on first use --------------------------------------------------
    @property
    def mirror(self) -> Any:
        if self._mirror is None:
            if not self.settings.openlibrary_mirror:
                raise RuntimeError("no Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
            self._mirror = market.open_mirror(self.settings)
        return self._mirror

    @property
    def graph(self) -> Any:
        if self._graph is None:
            from ..graph import connect

            self._graph = connect(self.settings)
        return self._graph

    @property
    def ollama(self) -> ai.Ollama:
        if self._ollama is None:
            self._ollama = ai.ollama(self.settings)
        return self._ollama

    def _shop_ok(self) -> bool:
        """Whether the shop's database answers."""
        try:
            connection.ensure_connection()
        except DatabaseError:
            return False
        return True

    @staticmethod
    def _book_id(book_id: Any) -> int:
        try:
            return int(book_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"not a book id: {book_id!r}") from exc

    # -- Open Library -------------------------------------------------------------------------
    def _work_summary(self, row: Any) -> dict[str, Any]:
        return {"work_id": f"OL{row['id']}W", "title": row["title"], "subtitle": row["subtitle"],
                "authors": self.mirror.author_names(row)[:5], "first_published": row["first_publish_year"],
                "editions": row["edition_count"],
                "cover": f"https://covers.openlibrary.org/b/id/{row['cover_id']}-M.jpg" if row["cover_id"] else None}

    def search_books(self, title: str = "", author: str = "", text: str = "", limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 50))
        if title or author:
            rows = self.mirror.search_works(title or None, author or None, limit=limit)
            if not rows and title:
                rows = self.mirror.general(f"{title} {author}", limit=limit)
        elif text:
            rows = self.mirror.general(text, limit=limit)
        else:
            raise ValueError("give a title, an author or some text")
        return [self._work_summary(r) for r in rows]

    def book_by_isbn(self, isbn: str) -> dict[str, Any]:
        isbn13 = isbnlib.normalize(isbn)
        if not isbn13:
            raise ValueError(f"not a valid ISBN: {isbn}")
        ed = self.mirror.edition_by_isbn(isbn13)
        if ed is None:
            return {"isbn13": isbn13, "found": False}
        work = self.mirror.work(ed.work_key) if ed.work_key else None
        shop = (list(Book.objects.filter(Q(isbn13=isbn13) | Q(id__in=BookEdition.objects.filter(isbn13=isbn13).values("book_id")))
                     .order_by("id").values("id", "title")) if self._shop_ok() else [])
        return {"isbn13": isbn13, "found": True, "edition": _edition(ed), "work": self._work_summary(work) if work else None,
                "in_shop": shop}

    def work_details(self, work_id: str) -> dict[str, Any]:
        row = self.mirror.work(f"/works/OL{_work_id(work_id)}W")
        if row is None:
            return {"work_id": work_id, "found": False}
        out = self._work_summary(row)
        out["description"] = row["description"]
        out["subjects"] = json.loads(row["subjects"]) if row["subjects"] else []
        out["open_library"] = f"https://openlibrary.org/works/OL{row['id']}W"
        return out

    def work_editions(self, work_id: str, publisher: str = "", before_year: int | None = None, format: str = "",
                      limit: int = 25) -> list[dict[str, Any]]:
        from ..enrich import editions as editions_mod

        eds = self.mirror.editions(f"/works/OL{_work_id(work_id)}W")
        if publisher:
            eds = [e for e in eds if editions_mod.publisher_match(publisher, e.publishers) >= 0.8]
        if before_year:
            eds = [e for e in eds if e.year and e.year <= before_year]
        if format:
            want = editions_mod.binding_family(format)
            eds = [e for e in eds if editions_mod.binding_family(e.physical_format) == want]
        eds.sort(key=lambda e: (e.year or 9999, e.isbn13 is None))
        return [_edition(e) for e in eds[: max(1, min(int(limit), 200))]]

    def author_works(self, author: str, limit: int = 25) -> list[dict[str, Any]]:
        return [self._work_summary(r) for r in self.mirror.by_author(author, limit=max(1, min(int(limit), 100)))]

    # -- the graph ----------------------------------------------------------------------------
    def related_works(self, work_id: str, limit: int = 10) -> list[dict[str, Any]]:
        work = _work_id(work_id)
        rows = self.graph.related_works(work, limit=max(1, min(int(limit), 50)))
        return [{**r, "work_id": f"OL{r['work_id']}W"} for r in rows]

    def semantic_search(self, query: str, limit: int = 10, shop_only: bool = False) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 50))
        try:
            graph = self.graph
        except RuntimeError:
            if not self._shop_ok():
                raise
            # no graph: search the shop's own embeddings
            return [_shop_summary(b) for b in ai.semantic_search(self.ollama, query, limit=limit)]
        vector = self.ollama.embed([query], query=True)[0]
        return [{**r, "work_id": f"OL{r['work_id']}W"} for r in graph.semantic(vector, limit=limit, shop_only=shop_only)]

    def graph_query(self, cypher: str, params: dict[str, Any] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if WRITE_WORDS.search(cypher):
            raise ValueError("graph_query is read-only: no CREATE, MERGE, SET, DELETE, REMOVE, DROP, LOAD CSV or admin procedures")
        rows = self.graph.read(cypher, **(params or {}))
        return rows[: max(1, min(int(limit), 1000))]

    # -- the shop -----------------------------------------------------------------------------
    def shop_search(self, query: str, limit: int = 20) -> dict[str, Any]:
        found = search.search(search.parse(query, limit=max(1, min(int(limit), 100))))
        return {"total": found["total"], "books": [_shop_summary(b) for b in found["items"]]}

    def shop_book(self, book_id: int) -> dict[str, Any]:
        from ..enrich.editions import editions_of
        from ..scan.cards import cards_of_book

        book = catalog.get_book(self._book_id(book_id))
        if book is None:
            return {"book_id": book_id, "found": False}
        book["editions"] = editions_of(book["id"])
        book["cards"] = [{k: v for k, v in c.items() if k != "image"} for c in cards_of_book(book["id"])]
        value = market.value_of(book["id"])
        book["value"] = {k: v for k, v in value.items() if k != "detail"} if value else None
        book["rarity"] = rarity.rarity_of(book["id"])
        return book

    def _require(self, book_id: Any) -> int:
        book_id = self._book_id(book_id)
        if not Book.objects.filter(id=book_id).exists():
            raise ValueError(f"the shop has no book {book_id}")
        return book_id

    def book_market_value(self, book_id: int) -> dict[str, Any]:
        found = market.book_market(self._require(book_id))
        found["history"] = found["history"][:20]
        if found["value"]:
            found["value"].pop("detail", None)
        for q in found["quotes"]:
            q.pop("id", None)
        return found

    def market_summary(self, limit: int = 20) -> dict[str, Any]:
        return market.summary(top=max(1, min(int(limit), 100)))

    def ask_shop(self, question: str) -> dict[str, Any]:
        result = ai.ask(self.ollama, question)
        return {"answer": result["answer"], "books": [_shop_summary(b) for b in result["books"]],
                "passages": result.get("passages", [])}

    def search_inside_books(self, query: str, book_id: int | None = None, mode: str = "words", limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 50))
        book = self._book_id(book_id) if book_id is not None else None
        if mode == "meaning":
            return ai.semantic_inside(self.ollama, query, limit=limit, book_id=book)
        if mode != "words":
            raise ValueError("mode is words or meaning")
        hits = booktext.search_inside(query, book_id=book, limit=limit)["items"]
        for h in hits:
            h["snippet"] = (h["snippet"] or "").replace(booktext.SNIPPET_OPEN, "«").replace(booktext.SNIPPET_CLOSE, "»")
        return hits

    def book_contents(self, book_id: int) -> dict[str, Any]:
        return booktext.contents(self._require(book_id))

    def read_book_pages(self, book_id: int, start: int | None = None, end: int | None = None,
                        chapter: int | None = None) -> dict[str, Any]:
        return booktext.read_pages(self._book_id(book_id), start=start, end=end, chapter=chapter, limit=10)

    def about(self) -> str:
        parts = [INSTRUCTIONS, ""]
        try:
            parts.append("Open Library mirror: " + json.dumps(self.mirror.meta))
        except (RuntimeError, OSError, ImportError) as exc:
            parts.append(f"Open Library mirror: unavailable ({exc})")
        if self._shop_ok():
            try:
                parts.append(f"Shop catalog: {Book.objects.count()} books")
                inside = booktext.inside_totals()
                parts.append(f"Scanned inside: {inside['pages']} pages of {inside['books']} books")
                valued = BookValue.objects.aggregate(n=Count("pk"), market=Count("pk", filter=~Q(basis="similar")))
                parts.append(f"Valued: {valued['n']} books, {valued['market']} of them from their own or their work's market prices")
                rare = dict(BookRarity.objects.filter(level__in=rarity.LEVELS).values("level").annotate(n=Count("pk"))
                            .values_list("level", "n"))
                parts.append(f"Signs of rarity: {rare.get('rare', 0)} books read rare, {rare.get('scarce', 0)} scarce")
            except DatabaseError as exc:   # a database not migrated yet: say so, and still describe the rest
                parts.append(f"Shop catalog: unavailable ({str(exc).strip().splitlines()[0]})")
        else:
            parts.append("Shop catalog: unavailable (its database does not answer)")
        parts += ["", "Shop tables (Postgres; the shop tools read them, there is no SQL tool):", shop_schema(),
                  "", "Graph schema:", GRAPH_SCHEMA]
        return "\n".join(parts)


def _edition(e: Any) -> dict[str, Any]:
    return {"edition_id": e.key.rsplit("/", 1)[-1], "title": e.title, "publishers": e.publishers, "published": e.publish_date,
            "year": e.year, "format": e.physical_format, "pages": e.pages, "isbn13": e.isbn13, "isbn10": e.isbn10,
            "series": e.series, "lc_class": e.lc_class, "dewey": e.dewey, "language": e.language, "cover": e.cover_url}


def _shop_summary(b: dict[str, Any]) -> dict[str, Any]:
    keep = ("id", "title", "subtitle", "authors", "published_year", "publisher", "isbn13", "edition_isbn", "cards", "score",
            "value_cents", "value_basis")
    return {k: b.get(k) for k in keep if b.get(k) not in (None, [], "")}


def expected_errors() -> tuple[type[BaseException], ...]:
    """Failures an assistant should read and act on (bad input, a part not configured or not running),
    as opposed to bugs."""
    errors: list[type[BaseException]] = [ValueError, RuntimeError, OSError, Unavailable, DatabaseError]
    try:
        from neo4j.exceptions import Neo4jError, ServiceUnavailable

        errors += [Neo4jError, ServiceUnavailable]
    except ImportError:
        pass   # the graph is optional: without its driver there are no graph errors to expect
    return tuple(errors)
