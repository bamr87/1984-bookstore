"""``bookstore text``: text from inside the books: pages scanned with ocrmd, their chapters, search and reading."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Optional

import typer
from django_typer.management import Typer

from .... import NAME
from ....catalog.services import get_book
from ....conf import current
from ....core import isbn as isbnlib
from ....core.records import Observation
from ....market import services as market
from ... import ai
from ... import services as booktext
from ...cli import emit, fail

app = Typer(help="Text from inside the books: pages scanned with ocrmd, their chapters, search and reading.", no_args_is_help=True)

JsonOption = Annotated[bool, typer.Option("--json", help="Print JSON instead of text.")]


def _which_book(exc: booktext.BookTextError) -> str:
    return str(exc) + "".join(f"\n  book {c['id']}: {c['title']} — {', '.join(c['authors'])} (likeness {c['score']})" for c in exc.candidates)


def _create(document: booktext.Document, isbn: str | None, settings: Any) -> int:
    """No such book yet: make it through intake from the export's catalogue entry (title, author, ISBN)."""
    from ....enrich.providers import Lookup
    from ....intake.services import ingest

    meta = document.meta
    authors = meta.get("author") or []
    year = str(meta.get("year") or "")
    obs = Observation(source="ocrmd", source_ref=document.slug, title=meta.get("title") if isinstance(meta.get("title"), str) else None,
                      authors=[authors] if isinstance(authors, str) else [a for a in authors if isinstance(a, str)],
                      isbn=isbnlib.to_isbn13(str(isbn or meta.get("isbn") or "")) or None,
                      publisher=meta.get("publisher") if isinstance(meta.get("publisher"), str) else None,
                      year=int(year) if year.isdigit() else None,
                      raw={"ocrmd": {"document": document.slug, "meta": meta}})
    if not (obs.isbn or obs.title):
        fail("--create needs the export to name a title or an ISBN (ocrmd's document.yaml)")
    scan = ingest(settings, Lookup(settings), obs)
    if not scan.get("book_id"):
        fail(f"scan {scan['id']} for {document.slug!r} waits for review ({scan['status']}): accept it "
             f"(bookstore review accept {scan['id']}), then import again")
    typer.echo(f"created book {scan['book_id']} through intake (scan {scan['id']})")
    return int(scan["book_id"])


@app.command("import")
def import_text(
    path: Annotated[Optional[Path], typer.Argument(help="An ocrmd export (`ocrmd export --format json` or jsonl), or its folder.")] = None,
    doc: Annotated[Optional[str], typer.Option("--doc", help="An ocrmd document slug, found under BOOKSTORE_OCRMD_ROOT/export/.")] = None,
    book: Annotated[Optional[int], typer.Option("--book", help=f"The book these pages are from (its id in {NAME}).")] = None,
    isbn: Annotated[Optional[str], typer.Option("--isbn", help="Or the book's ISBN.")] = None,
    create: Annotated[bool, typer.Option("--create", help="No such book yet: create it through intake from the document's title, author and ISBN.")] = False,
    offline: Annotated[bool, typer.Option("--offline", help="With --create: match from cached metadata only, with no network requests.")] = False,
) -> None:
    """Attach a book's scanned pages from ocrmd: chapters, full-text search, the copyright page as edition evidence."""
    settings = current()
    if offline:
        settings = settings.override(offline=True)
    try:
        if path is None:
            if not doc:
                fail("name an export file, or --doc SLUG with BOOKSTORE_OCRMD_ROOT set")
            if settings.ocrmd_root is None:
                fail("--doc needs BOOKSTORE_OCRMD_ROOT (ocrmd's root folder)")
            path = booktext.export_path(settings.ocrmd_root, doc)
        document = booktext.read_export(path)
        try:
            book_id = booktext.resolve_book(document, book_id=book, isbn=isbn)
        except booktext.BookTextError:
            if not create:
                raise
            book_id = _create(document, isbn, settings)
        result = booktext.attach(book_id, document)
    except booktext.BookTextError as exc:
        fail(_which_book(exc))
    title = (get_book(book_id) or {}).get("title")
    typer.echo(f"attached {result['pages']} page(s) of {document.slug!r} to book {book_id}: {title}; {result['chapters']} chapter(s)"
               + (f"; ISBN printed in the copy: {', '.join(result['printed_isbns'])}" if result["printed_isbns"] else ""))
    mirror = market.open_mirror(settings)
    if mirror is not None:
        from ....enrich.editions import enrich_book

        changed = enrich_book(mirror, book_id)
        if changed.get("probable_edition"):
            typer.echo(f"  probable edition {changed['probable_edition'].rsplit('/', 1)[-1]}"
                       + (f", ISBN {changed['probable_isbn']}" if changed.get("probable_isbn") else "") + " — confirm it on the book's page")


@app.command("show")
def show(book_id: int, as_json: JsonOption = False) -> None:
    """A book's scanned documents: chapters with their pages, and what its copyright page says."""
    if get_book(book_id) is None:
        fail(f"no book {book_id}")
    data = booktext.contents(book_id)
    if as_json:
        emit(data)
        return
    if not data["documents"]:
        typer.echo("no text from inside this book yet (bookstore text import)")
    for d in data["documents"]:
        statuses = ", ".join(f"{n} {s}" for s, n in sorted(d["statuses"].items()))
        typer.secho(f"{d['document']} — {d['pages']} page(s): {statuses}", bold=True)
        for ch in d["chapters"]:
            span = f"p. {ch['first_label']}–{ch['last_label']}" if ch["first_label"] else f"pages {ch['first_sequence']}–{ch['last_sequence']}"
            typer.echo(f"  {ch['ordinal']:>3}  {ch['title'][:70]:<70} {span:<16} {ch['words']:>7} words")
        f = d["facts"]
        for label, value in (("ISBN printed", ", ".join(e["isbn13"] + (f" ({e['qualifier']})" if e.get("qualifier") else "") for e in f.get("isbns", []))),
                             ("ISBN, unchecked", ", ".join(e["isbn13"] for e in f.get("unchecked_isbns", []))),
                             ("copyright", ", ".join(str(y) for y in f.get("copyright_years", []))),
                             ("edition", "; ".join(f.get("editions", []))), ("printing", f.get("printing")),
                             ("LCCN", f.get("lccn")), ("printed in", f.get("printed_in"))):
            if value:
                typer.echo(f"  {label:<16}{value}")


@app.command("read")
def read(
    book_id: int,
    chapter: Annotated[Optional[int], typer.Option(help="A chapter's number, as `text show` lists it.", min=0)] = None,
    start: Annotated[Optional[int], typer.Option(help="First page (sequence).", min=0)] = None,
    end: Annotated[Optional[int], typer.Option(help="Last page (sequence).", min=0)] = None,
) -> None:
    """Print a run of a book's pages (at most 20)."""
    try:
        data = booktext.read_pages(book_id, chapter=chapter, start=start, end=end)
    except booktext.BookTextError as exc:
        fail(str(exc))
    for p in data["items"]:
        typer.secho(f"— page {p['sequence']}" + (f" (p. {p['page_label']})" if p["page_label"] else "")
                    + (f" · {p['chapter']}" if p["chapter"] else "") + f" · {p['status']}", dim=True)
        typer.echo(p["text"] + "\n")
    if data["more_from"] is not None:
        typer.echo(f"(more from page {data['more_from']}: --start {data['more_from']})")


@app.command("search")
def search(
    words: Annotated[list[str], typer.Argument(help="Words to find inside the books.")],
    book: Annotated[Optional[int], typer.Option(help="Only inside this book.")] = None,
    meaning: Annotated[bool, typer.Option("--meaning", help="By meaning (needs BOOKSTORE_OLLAMA_URL and `bookstore embed`).")] = False,
    limit: Annotated[int, typer.Option(help="At most this many pages.", min=1, max=100)] = 20,
    as_json: JsonOption = False,
) -> None:
    """Find pages inside the books."""
    query = " ".join(words)
    if meaning:
        try:
            items = ai.semantic_inside(ai.ollama(current()), query, limit=limit, book_id=book)
        except ai.AIUnavailable as exc:
            fail(str(exc))
        hits = [{**i, "snippet": i["excerpt"]} for i in items]
    else:
        hits = booktext.search_inside(query, book_id=book, limit=limit)["items"]
    if as_json:
        emit(hits)
        return
    for h in hits:
        snippet = (h.get("snippet") or "").replace(booktext.SNIPPET_OPEN, "[").replace(booktext.SNIPPET_CLOSE, "]")
        typer.secho(f"book {h['book_id']} {h['title']} — page {h['sequence']}" + (f" (p. {h['page_label']})" if h["page_label"] else "")
                    + (f" · {h['chapter']}" if h.get("chapter") else ""), bold=True)
        typer.echo("  " + " ".join(snippet.split()))
    if not hits:
        typer.echo("nothing inside the books matches")


@app.command("remove")
def remove(book_id: int, document: str) -> None:
    """Detach a scanned document (its pages, chapters and embeddings) from a book."""
    try:
        booktext.detach(book_id, document)
    except booktext.BookTextError as exc:
        fail(str(exc))
    typer.echo(f"removed {document!r} from book {book_id}")
