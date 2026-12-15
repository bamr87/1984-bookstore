"""An MCP server over every book: the Open Library mirror, the Neo4j graph and the shop's catalog.

AI assistants (Claude Code, Claude Desktop, any MCP client) get read-only tools to search tens of
millions of works by title, author or meaning, resolve ISBNs, list a work's editions, walk the graph
(authors, subjects, series, publishers), run read-only Cypher, and look into the shop: its books,
their inventory cards, the editions those cards point to, the text scanned from inside them
(chapters, the copyright page, any page) with ocrmd, and what each is worth on the open market.

    bookstore-mcp                        # stdio; configure with the same variables as the app (DATABASE_URL, BOOKSTORE_*)
    claude mcp add books -- ssh gpu-host 'cd ~/dev/bookstore && .venv/bin/bookstore-mcp'

Every part is optional: without the graph the graph tools say so, without Ollama search by meaning
says so, and the rest still works. The shop's database is opened read-only: every transaction the
server starts is ``READ ONLY``, so no tool can change the shop.
"""

from __future__ import annotations

import functools
import os
from typing import Any

from .. import NAME, SLUG, __version__


def build_server(settings: Any = None):
    """The MCP server, its tools registered (Django must be set up: ``main`` does it)."""
    from django.db import close_old_connections
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    from ..conf import current
    from .tools import INSTRUCTIONS, Tools, expected_errors

    tools = Tools(settings or current())
    server = MCPServer(SLUG, title=NAME, instructions=INSTRUCTIONS, version=__version__, website_url="https://github.com/bamr87/1984-bookstore")
    ro = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    expected = expected_errors()
    register = server.tool

    def tool(**kwargs: Any):
        """``server.tool`` whose expected failures reach the client with their message (the SDK hides the
        message of any exception that is not a ToolError), and whose database connection is looked after
        like a request's: a stale or broken one is replaced before and after each call."""
        def wrap(fn):
            @functools.wraps(fn)
            def guarded(*args: Any, **kw: Any) -> Any:
                close_old_connections()
                try:
                    return fn(*args, **kw)
                except expected as exc:
                    raise ToolError(str(exc)) from exc
                finally:
                    close_old_connections()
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
        """Find pages inside the shop's books (scanned with ocrmd): by words (every word, by its stem; matches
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

    @server.resource("bookstore://schema", name="schema", description="What the tools reach: the shop's tables and the graph's schema.",
                     mime_type="text/plain")
    def schema() -> str:
        close_old_connections()
        try:
            return tools.about()
        finally:
            close_old_connections()

    server.tools_impl = tools  # for tests and introspection
    return server


def main() -> None:
    """``bookstore-mcp``: set Django up on the shop's settings, make its database read-only, and serve over stdio."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bookstore.settings")
    import django

    django.setup()
    from django.db.backends.signals import connection_created

    from .tools import read_only_session

    connection_created.connect(read_only_session)
    build_server().run("stdio")


if __name__ == "__main__":
    main()
