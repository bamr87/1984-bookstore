"""An MCP server over every book: the Open Library mirror, the Neo4j graph and the shop's catalog.

AI assistants (Claude Code, Claude Desktop, any MCP client) get read-only tools to search tens of
millions of works by title, author or meaning, resolve ISBNs, list a work's editions, walk the graph
(authors, subjects, series, publishers), run read-only Cypher, and look into the shop: its books,
their inventory cards, the editions those cards point to, the text scanned from inside them
(chapters, the copyright page, any page) with ocrmd, and what each is worth on the open market.

    bookstore-mcp                        # stdio; configure with the same BOOKSTORE_* variables as the app
    claude mcp add books -- ssh gpu-host 'cd ~/dev/bookstore && .venv/bin/bookstore-mcp'

Every part is optional: without the graph the graph tools say so, without Ollama search by meaning
says so, and the rest still works.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import NAME, SLUG, __version__, ai, booktext, catalog, market, rarity, search
from . import isbn as isbnlib
from .config import Settings, load_settings
from .enrich import editions as editions_mod
from .enrich.mirror import Mirror
from .scan.cards import cards_of_book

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

WRITE_WORDS = re.compile(r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|LOAD\s+CSV|FOREACH|CALL\s+apoc\.|CALL\s+dbms\.)\b", re.I)


def _work_id(value: str | int) -> int:
    m = re.fullmatch(r"(?:/works/)?OL(\d+)W", str(value).strip()) or re.fullmatch(r"(\d+)", str(value).strip())
    if not m:
        raise ValueError(f"not a work id: {value!r} (expected like OL45883W)")
    return int(m.group(1))


class Tools:
    """The tools' logic, without MCP: open what is configured, answer in plain JSON."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._mirror: Mirror | None = None
        self._shop: sqlite3.Connection | None = None
        self._graph: Any = None
        self._ollama: ai.Ollama | None = None

    # -- the parts, each opened on first use --------------------------------------------------
    @property
    def mirror(self) -> Mirror:
        if self._mirror is None:
            if not self.settings.openlibrary_mirror:
                raise RuntimeError("no Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
            self._mirror = Mirror(self.settings.openlibrary_mirror)
        return self._mirror

    @property
    def shop(self) -> sqlite3.Connection:
        if self._shop is None:
            path = Path(self.settings.db_path)
            if not path.exists():
                raise RuntimeError(f"no shop catalog at {path}: set BOOKSTORE_DB")
            self._shop = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
            self._shop.row_factory = sqlite3.Row
        return self._shop

    @property
    def graph(self) -> Any:
        if self._graph is None:
            from .graph import connect

            self._graph = connect(self.settings)
        return self._graph

    @property
    def ollama(self) -> ai.Ollama:
        if self._ollama is None:
            self._ollama = ai.Ollama(self.settings)
        return self._ollama

    # -- Open Library -------------------------------------------------------------------------
    def _work_summary(self, row: sqlite3.Row) -> dict[str, Any]:
        return {"work_id": f"OL{row['id']}W", "title": row["title"], "subtitle": row["subtitle"],
                "authors": self.mirror.author_names(row)[:5], "first_published": row["first_publish_year"],
                "editions": row["edition_count"],
                "cover": f"https://covers.openlibrary.org/b/id/{row['cover_id']}-M.jpg" if row["cover_id"] else None}

    def search_books(self, title: str = "", author: str = "", text: str = "", limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 50))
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
        shop = [dict(r) for r in self.shop.execute(
            "SELECT b.id, b.title FROM books b WHERE b.isbn13 = ? OR b.id IN (SELECT book_id FROM book_editions WHERE isbn13 = ?)",
            (isbn13, isbn13))] if self._shop_ok() else []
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
        eds = self.mirror.editions(f"/works/OL{_work_id(work_id)}W")
        if publisher:
            eds = [e for e in eds if editions_mod.publisher_match(publisher, e.publishers) >= 0.8]
        if before_year:
            eds = [e for e in eds if e.year and e.year <= before_year]
        if format:
            want = editions_mod.binding_family(format)
            eds = [e for e in eds if editions_mod.binding_family(e.physical_format) == want]
        eds.sort(key=lambda e: (e.year or 9999, e.isbn13 is None))
        return [_edition(e) for e in eds[: max(1, min(limit, 200))]]

    def author_works(self, author: str, limit: int = 25) -> list[dict[str, Any]]:
        return [self._work_summary(r) for r in self.mirror.by_author(author, limit=max(1, min(limit, 100)))]

    # -- the graph ----------------------------------------------------------------------------
    def related_works(self, work_id: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.graph.related_works(_work_id(work_id), limit=max(1, min(limit, 50)))
        return [{**r, "work_id": f"OL{r['work_id']}W"} for r in rows]

    def semantic_search(self, query: str, limit: int = 10, shop_only: bool = False) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 50))
        vector = self.ollama.embed([query], query=True)[0]
        try:
            rows = self.graph.semantic(vector, limit=limit, shop_only=shop_only)
            return [{**r, "work_id": f"OL{r['work_id']}W"} for r in rows]
        except RuntimeError:
            if not self._shop_ok():
                raise
            # no graph: search the shop's own embeddings
            return [_shop_summary(b) for b in ai.semantic_search(self.shop, self.ollama, query, limit=limit)]

    def graph_query(self, cypher: str, params: dict[str, Any] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if WRITE_WORDS.search(cypher):
            raise ValueError("graph_query is read-only: no CREATE, MERGE, SET, DELETE, REMOVE, DROP, LOAD CSV or admin procedures")
        rows = self.graph.read(cypher, **(params or {}))
        return rows[: max(1, min(limit, 1000))]

    # -- the shop -----------------------------------------------------------------------------
    def _shop_ok(self) -> bool:
        try:
            return self.shop is not None
        except RuntimeError:
            return False

    def shop_search(self, query: str, limit: int = 20) -> dict[str, Any]:
        found = search.search(self.shop, search.parse(query, limit=max(1, min(limit, 100))))
        return {"total": found["total"], "books": [_shop_summary(b) for b in found["items"]]}

    def shop_book(self, book_id: int) -> dict[str, Any]:
        book = catalog.get_book(self.shop, int(book_id))
        if book is None:
            return {"book_id": book_id, "found": False}
        book["editions"] = editions_mod.editions_of(self.shop, book["id"])
        book["cards"] = [{k: v for k, v in c.items() if k != "image"} for c in cards_of_book(self.shop, book["id"])]
        value = market.value_of(self.shop, book["id"])
        book["value"] = {k: v for k, v in value.items() if k != "detail"} if value else None
        book["rarity"] = rarity.rarity_of(self.shop, book["id"])
        return book

    def book_market_value(self, book_id: int) -> dict[str, Any]:
        if catalog.get_book(self.shop, int(book_id)) is None:
            raise ValueError(f"the shop has no book {book_id}")
        found = market.book_market(self.shop, int(book_id))
        found["history"] = found["history"][:20]
        if found["value"]:
            found["value"].pop("detail", None)
        for q in found["quotes"]:
            q.pop("id", None)
        return found

    def market_summary(self, limit: int = 20) -> dict[str, Any]:
        return market.summary(self.shop, top=max(1, min(int(limit), 100)))

    def ask_shop(self, question: str) -> dict[str, Any]:
        result = ai.ask(self.shop, self.ollama, question)
        return {"answer": result["answer"], "books": [_shop_summary(b) for b in result["books"]],
                "passages": result.get("passages", [])}

    def search_inside_books(self, query: str, book_id: int | None = None, mode: str = "words", limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 50))
        if mode == "meaning":
            return ai.semantic_inside(self.shop, self.ollama, query, limit=limit, book_id=book_id)
        if mode != "words":
            raise ValueError("mode is words or meaning")
        hits = booktext.search_inside(self.shop, query, book_id=book_id, limit=limit)["items"]
        for h in hits:
            h["snippet"] = h["snippet"].replace(booktext.SNIPPET_OPEN, "«").replace(booktext.SNIPPET_CLOSE, "»")
        return hits

    def book_contents(self, book_id: int) -> dict[str, Any]:
        if catalog.get_book(self.shop, int(book_id)) is None:
            raise ValueError(f"the shop has no book {book_id}")
        return booktext.contents(self.shop, int(book_id))

    def read_book_pages(self, book_id: int, start: int | None = None, end: int | None = None,
                        chapter: int | None = None) -> dict[str, Any]:
        return booktext.read_pages(self.shop, int(book_id), start=start, end=end, chapter=chapter, limit=10)

    def about(self) -> str:
        parts = [INSTRUCTIONS, ""]
        try:
            parts.append("Open Library mirror: " + json.dumps(self.mirror.meta))
        except RuntimeError as exc:
            parts.append(f"Open Library mirror: unavailable ({exc})")
        if self._shop_ok():
            n = self.shop.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            parts.append(f"Shop catalog: {n} books")
            try:
                inside = self.shop.execute("SELECT COUNT(DISTINCT book_id), COALESCE(SUM(pages), 0) FROM book_texts").fetchone()
                parts.append(f"Scanned inside: {inside[1]} pages of {inside[0]} books")
                valued = self.shop.execute("SELECT COUNT(*), SUM(basis != 'similar') FROM book_values").fetchone()
                parts.append(f"Valued: {valued[0]} books, {valued[1] or 0} of them from their own or their work's market prices")
                rare = self.shop.execute("SELECT SUM(level = 'rare'), SUM(level = 'scarce') FROM book_rarity").fetchone()
                parts.append(f"Signs of rarity: {rare[0] or 0} books read rare, {rare[1] or 0} scarce")
            except sqlite3.OperationalError:
                pass
        parts += ["", "Graph schema:", GRAPH_SCHEMA]
        return "\n".join(parts)


def _edition(e: Any) -> dict[str, Any]:
    return {"edition_id": e.key.rsplit("/", 1)[-1], "title": e.title, "publishers": e.publishers, "published": e.publish_date,
            "year": e.year, "format": e.physical_format, "pages": e.pages, "isbn13": e.isbn13, "isbn10": e.isbn10,
            "series": e.series, "lc_class": e.lc_class, "dewey": e.dewey, "language": e.language, "cover": e.cover_url}


def _shop_summary(b: dict[str, Any]) -> dict[str, Any]:
    keep = ("id", "title", "subtitle", "authors", "published_year", "publisher", "isbn13", "edition_isbn", "cards", "score",
            "value_cents", "value_basis")
    return {k: b.get(k) for k in keep if b.get(k) not in (None, [], "")}


def _expected_errors() -> tuple[type[BaseException], ...]:
    """Failures an assistant should read and act on (bad input, a part not configured or not running),
    as opposed to bugs."""
    errors: list[type[BaseException]] = [ValueError, RuntimeError, FileNotFoundError, ai.AIUnavailable, sqlite3.OperationalError]
    try:
        from neo4j.exceptions import Neo4jError, ServiceUnavailable

        errors += [Neo4jError, ServiceUnavailable]
    except ImportError:
        pass
    return tuple(errors)


def build_server(settings: Settings | None = None):
    import functools

    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    tools = Tools(settings or load_settings())
    server = MCPServer(SLUG, title=NAME, instructions=INSTRUCTIONS, version=__version__, website_url="https://github.com/bamr87/1984-bookstore")
    ro = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    expected = _expected_errors()
    register = server.tool

    def tool(**kwargs: Any):
        """``server.tool`` whose expected failures reach the client with their message (the SDK hides
        the message of any exception that is not a ToolError)."""
        def wrap(fn):
            @functools.wraps(fn)
            def guarded(*args: Any, **kw: Any) -> Any:
                try:
                    return fn(*args, **kw)
                except expected as exc:
                    raise ToolError(str(exc)) from exc
            return register(**kwargs)(guarded)
        return wrap

    server.tool = tool  # type: ignore[method-assign]

    @server.tool(annotations=ro)
    def search_books(title: str = "", author: str = "", text: str = "", limit: int = 10) -> list[dict[str, Any]]:
        """Search every work in Open Library by title and/or author ("Austen, Jane" or "Jane Austen"), or by free
        text. Misread words are forgiven where the rarer words still match. Most-published works first among equals."""
        return tools.search_books(title, author, text, limit)

    @server.tool(annotations=ro)
    def book_by_isbn(isbn: str) -> dict[str, Any]:
        """The edition behind an ISBN-10 or ISBN-13, its work, and whether the shop has it."""
        return tools.book_by_isbn(isbn)

    @server.tool(annotations=ro)
    def work_details(work_id: str) -> dict[str, Any]:
        """A work (e.g. OL45883W): title, authors, first publication, edition count, subjects, description, cover."""
        return tools.work_details(work_id)

    @server.tool(annotations=ro)
    def work_editions(work_id: str, publisher: str = "", before_year: int | None = None, format: str = "",
                      limit: int = 25) -> list[dict[str, Any]]:
        """A work's editions, oldest first, optionally only one publisher's, those published by a year, or paper/cloth."""
        return tools.work_editions(work_id, publisher, before_year, format, limit)

    @server.tool(annotations=ro)
    def author_works(author: str, limit: int = 25) -> list[dict[str, Any]]:
        """An author's works, most-published first."""
        return tools.author_works(author, limit)

    @server.tool(annotations=ro)
    def related_works(work_id: str, limit: int = 10) -> list[dict[str, Any]]:
        """Works near this one in the graph: same authors, shared subjects, with the reasons."""
        return tools.related_works(work_id, limit)

    @server.tool(annotations=ro)
    def semantic_search(query: str, limit: int = 10, shop_only: bool = False) -> list[dict[str, Any]]:
        """Works by meaning ("a memoir of growing up in colonial Africa"), over the embedded works; shop_only keeps the shop's."""
        return tools.semantic_search(query, limit, shop_only)

    @server.tool(annotations=ro)
    def graph_query(cypher: str, params: dict[str, Any] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Run a read-only Cypher query on the book graph. Read the bookstore://schema resource first."""
        return tools.graph_query(cypher, params, limit)

    @server.tool(annotations=ro)
    def shop_search(query: str, limit: int = 20) -> dict[str, Any]:
        """Search the shop's catalog: words, or filters like author:austen subject:"science fiction" tag:brit
        publisher:penguin year:1950-1970 isbn:0140430164."""
        return tools.shop_search(query, limit)

    @server.tool(annotations=ro)
    def shop_book(book_id: int) -> dict[str, Any]:
        """One of the shop's books in full: metadata, its inventory card (prices, receipts, stock counts) and the
        editions the card points to, with their evidence."""
        return tools.shop_book(book_id)

    @server.tool(annotations=ro)
    def ask_shop(question: str) -> dict[str, Any]:
        """Ask the shop's catalog a question; a local model answers from the books it retrieves, citing them."""
        return tools.ask_shop(question)

    @server.tool(annotations=ro)
    def search_inside_books(query: str, book_id: int | None = None, mode: str = "words", limit: int = 10) -> list[dict[str, Any]]:
        """Find pages inside the shop's books (scanned with ocrmd): by words (every word, as a prefix; matches
        marked with «») or by meaning ("meaning", needs the page embeddings). Optionally inside one book."""
        return tools.search_inside_books(query, book_id, mode, limit)

    @server.tool(annotations=ro)
    def book_contents(book_id: int) -> dict[str, Any]:
        """What was scanned from inside one of the shop's books: its chapters with page ranges and word counts,
        how well each page was read, and its copyright page (printed ISBNs, copyright years, edition, printing)."""
        return tools.book_contents(book_id)

    @server.tool(annotations=ro)
    def read_book_pages(book_id: int, start: int | None = None, end: int | None = None, chapter: int | None = None) -> dict[str, Any]:
        """Up to 10 pages of a book's text, by page sequence (start/end) or one chapter (its ordinal from
        book_contents); `more_from` says where the next run starts."""
        return tools.read_book_pages(book_id, start, end, chapter)

    @server.tool(annotations=ro)
    def book_market_value(book_id: int) -> dict[str, Any]:
        """What one of the shop's books is worth: its estimated retail value for a used copy (cents), the range,
        the basis (its edition, other editions of the work, a title search, or similar books) and confidence;
        the latest open-market prices for each ISBN behind it; their history; the price on its 1978-84 card;
        and its signs of rarity (a score, rare or scarce, and the reason for each sign)."""
        return tools.book_market_value(book_id)

    @server.tool(annotations=ro)
    def market_summary(limit: int = 20) -> dict[str, Any]:
        """The catalog on the open market: how many books are valued and on what basis, the total and median value,
        how many ISBNs each source priced, the `limit` books worth most, and the `limit` that read rarest, with their signs."""
        return tools.market_summary(limit)

    @server.resource("bookstore://schema", name="schema", description="What the tools reach, and the graph's schema.",
                     mime_type="text/plain")
    def schema() -> str:
        return tools.about()

    server.tools_impl = tools  # for tests and introspection
    return server


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
