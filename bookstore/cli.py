"""The ``bookstore`` command line: every capability of the platform, scriptable."""

from __future__ import annotations

import json
import sys
import unicodedata
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Optional

import typer

from . import NAME, __version__, analytics, booktext, catalog, intake, inventory, market, organize, search, transfer
from . import isbn as isbnlib
from .catalog import CatalogError
from .config import Settings, load_settings
from .db import connect
from .enrich import Lookup, editions
from .intake import IntakeError
from .inventory import InventoryError
from .logs import setup as setup_logging
from .models import Observation
from .money import fmt as fmt_money
from .money import parse as parse_money
from .organize import OrganizeError
from .scan.cards import cards_of_book

app = typer.Typer(help="1984 Bookstore: scan, catalog, track, search, organize and analyze a stock of books.", no_args_is_help=True, add_completion=False,
                  invoke_without_command=True)
import_app = typer.Typer(help="Bring records in: spreadsheets, digitized inventory cards, Document AI card scans, the 2023 legacy data.", no_args_is_help=True)
graph_app = typer.Typer(help="Open Library and the shop as a property graph (Neo4j) for retrieval and AI.", no_args_is_help=True)
covers_app = typer.Typer(help="Front covers as local files.", no_args_is_help=True)
market_app = typer.Typer(help="The open market: prices for the catalog's ISBNs, and an estimated retail value for every book.",
                         no_args_is_help=True)
text_app = typer.Typer(help="Text from inside the books: pages scanned with ocrmd, their chapters, search and reading.", no_args_is_help=True)
mirror_app = typer.Typer(help="A local Open Library built from its data dumps: build it, look things up in it.", no_args_is_help=True)
review_app = typer.Typer(help="The review queue: scans whose match was not certain.", no_args_is_help=True)
collection_app = typer.Typer(help="Hand-picked groups of books (a display table, a catalogue, a want list).", no_args_is_help=True)
report_app = typer.Typer(help="Analysis of the stock, the sales and the catalog.", no_args_is_help=True)
app.add_typer(import_app, name="import")
app.add_typer(review_app, name="review")
app.add_typer(collection_app, name="collection")
app.add_typer(report_app, name="report")
app.add_typer(mirror_app, name="mirror")
app.add_typer(graph_app, name="graph")
app.add_typer(covers_app, name="covers")
app.add_typer(text_app, name="text")
app.add_typer(market_app, name="market")

DbOption = Annotated[Optional[Path], typer.Option("--db", help="Database file (default: $BOOKSTORE_DB or ./bookstore.db).", envvar="BOOKSTORE_DB")]
JsonOption = Annotated[bool, typer.Option("--json", help="Print JSON instead of a table.")]


class Ctx:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._conn = None
        self._lookup = None

    @property
    def conn(self):
        if self._conn is None:
            self._conn = connect(self.settings.db_path)
        return self._conn

    @property
    def lookup(self) -> Lookup:
        if self._lookup is None:
            self._lookup = Lookup(self.conn, self.settings)
        return self._lookup


def _ctx(ctx: typer.Context) -> Ctx:
    return ctx.obj


@app.callback()
def main(
    ctx: typer.Context,
    db: DbOption = None,
    offline: Annotated[bool, typer.Option("--offline", help="Use only cached metadata; make no network requests.")] = False,
    version: Annotated[bool, typer.Option("--version", help="Show the version and exit.", is_eager=True)] = False,
):
    if version:
        typer.echo(f"{NAME} {__version__}")
        raise typer.Exit()
    try:
        settings = load_settings().with_db(db)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if offline:
        from dataclasses import replace

        settings = replace(settings, offline=True)
    setup_logging(settings.log_level, settings.log_format)
    ctx.obj = Ctx(settings)
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit()


def fail(message: str) -> None:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def emit(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def table(rows: list[dict[str, Any]], columns: list[tuple[str, str]], *, empty: str = "(nothing)") -> None:
    if not rows:
        typer.echo(empty)
        return
    # composed (NFC), so a decomposed accent, as Open Library stores some, pads as the one letter it shows as
    cells = [[("" if r.get(k) is None else unicodedata.normalize("NFC", str(r.get(k)))) for k, _ in columns] for r in rows]
    widths = [min(max(len(h), *(len(c[i]) for c in cells)), 60) for i, (_, h) in enumerate(columns)]
    typer.echo("  ".join(h.ljust(w) for (_, h), w in zip(columns, widths, strict=True)))
    typer.echo("  ".join("-" * w for w in widths))
    for row in cells:
        typer.echo("  ".join((c if len(c) <= w else c[: w - 1] + "…").ljust(w) for c, w in zip(row, widths, strict=True)))


def money(value: Optional[str], what: str) -> Optional[int]:
    try:
        return parse_money(value)
    except ValueError as exc:
        fail(f"{what}: {exc}")
        return None


def _errors(func):
    """Turn the platform's own errors into a one-line message and exit code 1."""
    import functools

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except booktext.BookTextError as exc:
            fail(str(exc) + "".join(f"\n  book {c['id']}: {c['title']} — {', '.join(c['authors'])} (likeness {c['score']})"
                                    for c in exc.candidates))
        except (CatalogError, InventoryError, IntakeError, OrganizeError) as exc:
            fail(str(exc))

    return wrapper


def show_scan(scan: dict[str, Any], conn=None) -> None:
    parsed = scan["parsed"]
    what = parsed.get("isbn") or " / ".join(x for x in (parsed.get("title"), ", ".join(parsed.get("authors", []))) if x)
    status = scan["status"]
    colour = {"accepted": typer.colors.GREEN, "review": typer.colors.YELLOW, "rejected": typer.colors.RED}.get(status)
    typer.secho(f"scan {scan['id']} [{status}] {what}", fg=colour)
    if scan.get("book_id"):
        book = catalog.get_book(conn, scan["book_id"]) if conn is not None else None
        typer.echo(f"  -> book {scan['book_id']}" + (f": {book['title']} — {', '.join(book['authors'])} · in stock {book['stock']['in_stock']}" if book else ""))
    if scan.get("note") and status != "accepted":
        typer.echo(f"  {scan['note']}")
    if status == "review":
        for i, cand in enumerate(scan.get("candidates") or []):
            authors = ", ".join(cand.get("authors") or [])
            extra = " · ".join(str(x) for x in (cand.get("year"), cand.get("isbn13") or cand.get("work_key")) if x)
            typer.echo(f"  [{i}] {cand['score']:.2f}  {cand['title']} — {authors}  ({extra})")


# -- setup -----------------------------------------------------------------------------------------
@app.command()
def init(ctx: typer.Context):
    """Create (or upgrade) the database."""
    c = _ctx(ctx)
    from .db import version

    typer.echo(f"{c.settings.db_path}: schema version {version(c.conn)}")


@app.command()
def serve(
    ctx: typer.Context,
    host: Annotated[str, typer.Option(help="Interface to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port.", envvar="PORT")] = 8040,
):
    """Run the web app and the API (http://127.0.0.1:8040)."""
    import uvicorn

    from .api import create_app

    typer.echo(f"{NAME} {__version__} on http://{host}:{port}  (database: {_ctx(ctx).settings.db_path})")
    uvicorn.run(create_app(_ctx(ctx).settings), host=host, port=port, log_level="warning")


# -- cataloging ------------------------------------------------------------------------------------
@app.command()
@_errors
def add(
    ctx: typer.Context,
    isbn: Annotated[Optional[str], typer.Argument(help="ISBN-10 or ISBN-13. Looked up online unless --offline.")] = None,
    title: Annotated[Optional[str], typer.Option(help="Title, when there is no ISBN (or to override).")] = None,
    author: Annotated[Optional[list[str]], typer.Option("--author", "-a", help="Author; repeat for several.")] = None,
    receive: Annotated[int, typer.Option(help="Copies to put into stock.")] = 0,
    price: Annotated[Optional[str], typer.Option(help="Ticket price, e.g. 3.50.")] = None,
    cost: Annotated[Optional[str], typer.Option(help="What a copy cost the shop.")] = None,
    condition: Annotated[str, typer.Option(help="new, fine, very_good, good, fair or poor.")] = "good",
    location: Annotated[Optional[str], typer.Option(help="Shelf path, e.g. Fiction/British.")] = None,
    as_json: JsonOption = False,
):
    """Catalog one book by ISBN (looked up) or by title and author."""
    c = _ctx(ctx)
    isbn13 = isbnlib.normalize(isbn) if isbn else None
    if isbn and not isbn13:
        fail(f"not a valid ISBN: {isbn}")
    if not (isbn13 or title):
        fail("give an ISBN or --title")
    obs = Observation(source="cli", isbn=isbn13, title=title, authors=author or [], receive=receive,
                      price_cents=money(price, "price"), cost_cents=money(cost, "cost"), condition=condition, location=location)
    scan = intake.ingest(c.conn, c.settings, c.lookup, obs)
    if scan["status"] == "review" and isbn13 and not scan["candidates"] and title:
        scan = intake.accept(c.conn, scan["id"])
    if as_json:
        emit(scan)
    else:
        show_scan(scan, c.conn)
        if scan["status"] == "review":
            typer.echo(f"  choose: bookstore review accept {scan['id']} --candidate N   (or --title/--author to catalog as typed)")


@app.command()
@_errors
def scan(
    ctx: typer.Context,
    images: Annotated[Optional[list[Path]], typer.Argument(help="Photos of barcodes. Without any, read ISBNs typed or sent by a barcode scanner.")] = None,
    receive: Annotated[int, typer.Option(help="Copies to put into stock per scan (0 = catalog only).")] = 0,
    price: Annotated[Optional[str], typer.Option(help="Ticket price for received copies.")] = None,
    condition: Annotated[str, typer.Option(help="Condition of received copies.")] = "good",
    location: Annotated[Optional[str], typer.Option(help="Shelf for received copies.")] = None,
):
    """Scan books: barcode photos, or a USB/Bluetooth scanner (it types the ISBN and Enter)."""
    c = _ctx(ctx)
    price_cents = money(price, "price")

    def handle(code: str, source: str) -> None:
        isbn13 = isbnlib.from_barcode(code)
        if not isbn13:
            typer.secho(f"  {code!r} is not an ISBN (check digit or length is wrong)", fg=typer.colors.RED)
            return
        obs = Observation(source=source, isbn=isbn13, receive=receive, price_cents=price_cents, condition=condition, location=location)
        result = intake.ingest(c.conn, c.settings, c.lookup, obs)
        show_scan(result, c.conn)

    if images:
        from .scan.barcode import ScanDependencyError, read_isbns

        for image in images:
            try:
                found = read_isbns(image)
            except ScanDependencyError as exc:
                fail(str(exc))
            except (OSError, ValueError) as exc:
                typer.secho(f"{image}: {exc}", fg=typer.colors.RED)
                continue
            typer.echo(f"{image}: {len(found)} ISBN barcode(s)")
            for code in found:
                handle(code, "image")
        return
    interactive = sys.stdin.isatty()
    if interactive:
        typer.echo("Scan or type ISBNs; an empty line ends.")
    for line in sys.stdin:
        code = line.strip()
        if not code:
            if interactive:
                break
            continue
        handle(code, "wedge")


@app.command()
@_errors
def show(ctx: typer.Context, book_id: int, as_json: JsonOption = False):
    """Everything about one book: details, copies, history."""
    c = _ctx(ctx)
    book = catalog.get_book(c.conn, book_id)
    if book is None:
        fail(f"no book {book_id}")
    book["copies"] = inventory.list_copies(c.conn, book_id=book_id, limit=500)
    book["editions"] = editions.editions_of(c.conn, book_id)
    book["cards"] = cards_of_book(c.conn, book_id)
    if as_json:
        emit(book)
        return
    typer.secho(book["title"] + (f": {book['subtitle']}" if book["subtitle"] else ""), bold=True)
    for label, value in (
        ("by", ", ".join(book["authors"])), ("isbn", book["isbn13"]), ("published", " ".join(str(x) for x in (book["publisher"], book["published_year"]) if x)),
        ("binding", book["binding"]), ("pages", book["pages"]), ("subjects", "; ".join(book["subjects"][:8])), ("tags", ", ".join(book["tags"])),
        ("collections", ", ".join(book["collections"])), ("source", f"{book['source']}{' (verified)' if book['verified'] else ' (unverified)'}"),
    ):
        if value:
            typer.echo(f"  {label:<12}{value}")
    table([{**cp, "price": fmt_money(cp["price_cents"], c.settings.currency)} for cp in book["copies"]],
          [("sku", "SKU"), ("status", "STATUS"), ("condition", "CONDITION"), ("price", "PRICE"), ("location", "LOCATION")], empty="  no copies")
    for card in book["cards"]:
        f = card["card"]
        typer.echo(f"  card p.{card['page']}: " + " · ".join(str(x) for x in (f.get("publisher"), f.get("list_price"), f.get("binding"), f.get("section")) if x)
                   + "".join(f"\n    received {r['date']} × {r.get('quantity_as_written') or '?'}" for r in f.get("received") or []))
    inside = booktext.contents(c.conn, book_id)
    for doc in inside["documents"]:
        named = [ch for ch in doc["chapters"] if ch["title"] != booktext.FRONT_MATTER]
        typer.echo(f"  inside: {doc['pages']} page(s) from ocrmd {doc['document']!r}, {len(named)} chapter(s)"
                   + (f"; ISBN printed {', '.join(e['isbn13'] for e in doc['facts'].get('isbns', []))}" if doc["facts"].get("isbns") else "")
                   + "  (bookstore text show " + str(book_id) + ")")
    if book["editions"]:
        typer.echo("  editions (from the card's evidence):")
        for e in book["editions"]:
            mark = "confirmed" if e["confirmed"] else "probable" if e["probable"] else "possible"
            typer.echo(f"    {e['score']:.2f} {mark:<9} {e['isbn13'] or '(no ISBN)'}  {e['publisher'] or ''} {e['published_year'] or ''} {e['physical_format'] or ''}  [{e['edition_id']}]")


@app.command()
@_errors
def edit(
    ctx: typer.Context,
    book_id: int,
    title: Annotated[Optional[str], typer.Option()] = None,
    author: Annotated[Optional[list[str]], typer.Option("--author", "-a", help="Replaces the authors; repeat for several.")] = None,
    isbn: Annotated[Optional[str], typer.Option()] = None,
    publisher: Annotated[Optional[str], typer.Option()] = None,
    year: Annotated[Optional[int], typer.Option()] = None,
    binding: Annotated[Optional[str], typer.Option()] = None,
    subject: Annotated[Optional[list[str]], typer.Option("--subject", help="Replaces the subjects; repeat for several.")] = None,
    verified: Annotated[Optional[bool], typer.Option("--verified/--unverified")] = None,
):
    """Correct a catalog entry."""
    fields = {k: v for k, v in {"title": title, "authors": author, "isbn13": isbn, "publisher": publisher, "published_year": year,
                                "binding": binding, "subjects": subject, "verified": verified}.items() if v is not None}
    if not fields:
        fail("nothing to change")
    book = catalog.update_book(_ctx(ctx).conn, book_id, **fields)
    typer.echo(f"book {book_id} updated: {book['title']}")


# -- intake: imports and review --------------------------------------------------------------------
def _record_all(c: Ctx, items, label: str) -> dict[str, int]:
    tally = {"new": 0, "known": 0, "errors": 0, "skipped": 0}
    for where, obs in items:
        if obs is None:
            tally["skipped"] += 1
            continue
        if isinstance(obs, Exception):
            tally["errors"] += 1
            typer.secho(f"  {label} {where}: {obs}", fg=typer.colors.RED, err=True)
            continue
        try:
            _, created = intake.record(c.conn, obs)
        except IntakeError as exc:
            tally["errors"] += 1
            typer.secho(f"  {label} {where}: {exc}", fg=typer.colors.RED, err=True)
            continue
        tally["new" if created else "known"] += 1
    return tally


def _after_import(c: Ctx, tally: dict[str, int], process: bool) -> None:
    typer.echo(f"recorded {tally['new']} new scan(s); {tally['known']} already known; {tally['errors']} error(s)"
               + (f"; {tally['skipped']} blank page(s) skipped" if tally.get("skipped") else ""))
    if process and tally["new"]:
        run_matching(c, limit=None)
    elif tally["new"]:
        typer.echo("match them with: bookstore process")


@import_app.command("csv")
@_errors
def import_csv(
    ctx: typer.Context,
    path: Path,
    map_: Annotated[Optional[list[str]], typer.Option("--map", help="COLUMN=field, e.g. 'Book Name=title'. Fields: isbn title authors publisher year binding price cost quantity condition location section notes ref.")] = None,
    receive: Annotated[bool, typer.Option(help="Put each row's quantity (default 1) into stock when its scan is accepted.")] = False,
    process: Annotated[bool, typer.Option(help="Match the new records now.")] = False,
):
    """A spreadsheet of books (ISBN and/or title, author, price, quantity …)."""
    c = _ctx(ctx)
    mapping = dict(m.split("=", 1) for m in map_ or [] if "=" in m)
    rows = transfer.rows_to_observations(transfer.read_csv(path), source="csv", ref_prefix=path.name, mapping=mapping, receive=receive)
    _after_import(c, _record_all(c, rows, "row"), process)


@import_app.command("cards")
@_errors
def import_cards(
    ctx: typer.Context,
    folder: Annotated[Path, typer.Argument(help="The digitized cards: a folder holding json/page-NNNN.json (tools/digitize output).")],
    process: Annotated[bool, typer.Option(help="Match the new records now.")] = False,
):
    """Digitized inventory cards: each card's title, author, publisher, binding, prices and history."""
    from .scan.cards import iter_folder

    c = _ctx(ctx)
    _after_import(c, _record_all(c, ((p.name, o) for p, o in iter_folder(folder)), "page"), process)


@import_app.command("docai")
@_errors
def import_docai(
    ctx: typer.Context,
    folder: Path,
    receive: Annotated[bool, typer.Option(help="Put each card's quantity into stock (at its price) when accepted.")] = False,
    process: Annotated[bool, typer.Option(help="Match the new records now.")] = False,
):
    """A folder of Google Document AI JSON files (one per scanned inventory card)."""
    from .scan.docai import iter_folder

    c = _ctx(ctx)
    _after_import(c, _record_all(c, ((p.name, o) for p, o in iter_folder(folder, receive=receive)), "file"), process)


@import_app.command("legacy")
@_errors
def import_legacy(
    ctx: typer.Context,
    path: Annotated[Path, typer.Argument(help="The 2023 verified_output.csv.")] = Path("legacy/verified_output.csv"),
    process: Annotated[bool, typer.Option(help="Match the new records now (3,500 rows: about an hour at the polite request rate).")] = False,
):
    """The 2023 pipeline's output: every row re-matched, its old ISBN treated as a hint only."""
    c = _ctx(ctx)
    _after_import(c, _record_all(c, transfer.legacy_observations(path), "row"), process)


def run_matching(c: Ctx, *, limit: Optional[int], include_review: bool = False) -> dict[str, int]:
    def progress(scan: dict[str, Any]) -> None:
        mark = {"accepted": "+", "review": "?", "pending": "…"}.get(scan["status"], " ")
        what = scan["parsed"].get("isbn") or scan["parsed"].get("title") or ", ".join(scan["parsed"].get("authors", []))
        typer.echo(f" {mark} scan {scan['id']}: {what}" + (f"  ({scan['confidence']:.2f})" if scan.get("confidence") is not None else ""))

    tally = intake.process_pending(c.conn, c.settings, c.lookup, limit=limit, include_review=include_review, progress=progress)
    typer.echo(f"processed {tally['processed']}: {tally.get('accepted', 0)} accepted, {tally.get('review', 0)} to review, {tally.get('pending', 0)} still pending"
               + (f" · {c.lookup.requests} request(s), {c.lookup.cache_hits} cached" if tally["processed"] else ""))
    return tally


@app.command()
@_errors
def process(
    ctx: typer.Context,
    limit: Annotated[Optional[int], typer.Option(help="Stop after this many scans.")] = None,
    again: Annotated[bool, typer.Option("--again", help="Also re-match scans already waiting in review.")] = False,
    refresh: Annotated[bool, typer.Option("--refresh", help="Ask the providers again instead of using cached answers.")] = False,
):
    """Match pending scans against Open Library (and Google Books, with a key)."""
    c = _ctx(ctx)
    if refresh:
        with c.lookup.refreshing():
            run_matching(c, limit=limit, include_review=again)
    else:
        run_matching(c, limit=limit, include_review=again)


@app.command()
@_errors
def enrich(
    ctx: typer.Context,
    cards_only: Annotated[bool, typer.Option("--cards-only", help="Only books that came from inventory cards.")] = False,
    limit: Annotated[Optional[int], typer.Option(help="Stop after this many books.")] = None,
):
    """Fill books' gaps (description, subjects, cover, first year) from the Open Library mirror, and rank
    the editions each inventory card points to."""
    c = _ctx(ctx)
    mirror = c.lookup.mirror
    if mirror is None:
        fail("enrich needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR (see bookstore mirror build)")

    def progress(changed: dict[str, Any]) -> None:
        era = changed.get("era") or {}
        bits = [f"filled {', '.join(changed['filled'])}" if changed.get("filled") else "",
                f"probable ISBN {changed['probable_isbn']}" if changed.get("probable_isbn") else "",
                f"moved to the earlier record {era['work_key']}" if era.get("work_key") else "",
                f"first published {era['published_year'] or 'unknown'} (not after its card)" if "published_year" in era else ""]
        if any(bits):
            typer.echo(f"  book {changed['book_id']}: " + "; ".join(b for b in bits if b))

    tally = editions.enrich_all(c.conn, mirror, only_cards=cards_only, limit=limit, progress=progress)
    typer.echo(f"enriched {tally['books']} book(s): {tally['filled']} filled in, {tally['with_editions']} with editions ranked, "
               f"{tally['probable_edition']} with a probable edition, {tally['probable_isbn']} of them with its ISBN; "
               f"{tally['earlier_record']} moved off a later record of their work, {tally['year_corrected']} first years corrected")


@app.command()
@_errors
def embed(
    ctx: typer.Context,
    force: Annotated[bool, typer.Option("--force", help="Embed every book again, not only the changed ones.")] = False,
    limit: Annotated[Optional[int], typer.Option(help="Stop after this many books (and this many pages).")] = None,
    pages: Annotated[bool, typer.Option("--pages/--no-pages", help="Also embed the pages scanned inside books.")] = True,
):
    """Embed the catalog's books, and the pages scanned inside them, with the local Ollama
    (BOOKSTORE_OLLAMA_URL), for search by meaning and Ask."""
    from .ai import AIUnavailable, Ollama, embed_catalog, embed_pages

    c = _ctx(ctx)

    def progress(done: int, total: int) -> None:
        if done % 256 == 0 or done == total:
            typer.echo(f"  {done}/{total}")

    try:
        ollama = Ollama(c.settings)
        tally = embed_catalog(c.conn, ollama, force=force, limit=limit, progress=progress)
        typer.echo(f"embedded {tally['embedded']} book(s) with {ollama.embed_model}; {tally['books']} in the catalog")
        if pages:
            done = embed_pages(c.conn, ollama, force=force, limit=limit, progress=progress)
            typer.echo(f"embedded {done['embedded']} page(s) from inside books; {done['pages']} pages scanned")
    except AIUnavailable as exc:
        fail(str(exc))


@app.command()
@_errors
def ask(ctx: typer.Context, question: Annotated[list[str], typer.Argument(help="The question, in words.")], as_json: JsonOption = False):
    """Ask the catalog a question; the local chat model answers from the books it finds, citing them."""
    from .ai import AIUnavailable, Ollama
    from .ai import ask as ask_catalog

    c = _ctx(ctx)
    try:
        result = ask_catalog(c.conn, Ollama(c.settings), " ".join(question))
    except AIUnavailable as exc:
        fail(str(exc))
    if as_json:
        emit(result)
        return
    typer.echo(result["answer"])
    for b in result["books"]:
        typer.echo(f"  [{b['id']}] {b['title']} — {', '.join(b['authors'])}" + (f" ({b['published_year']})" if b.get("published_year") else ""))


@covers_app.command("fetch")
@_errors
def covers_fetch(
    ctx: typer.Context,
    folder: Annotated[Path, typer.Argument(help="Where the covers go ({cover id}-{size}.jpg); point BOOKSTORE_COVERS at it.")],
    sizes: Annotated[str, typer.Option(help="Open Library sizes: S, M, L.")] = "M,L",
    workers: Annotated[int, typer.Option(help="Downloads at a time.")] = 4,
):
    """Download the front cover of every catalogued book (and of the editions its card points to)."""
    from .covers import fetch

    c = _ctx(ctx)
    tally = fetch(c.conn, folder, sizes=tuple(x.strip().upper() for x in sizes.split(",") if x.strip()), workers=workers,
                  user_agent=c.settings.user_agent, progress=lambda n, total: typer.echo(f"  {n}/{total}"))
    typer.echo(f"{tally['covers']} cover(s) for the catalog: {tally['downloaded']} downloaded, {tally['missing']} missing at Open Library, "
               f"{tally['failed']} failed; set BOOKSTORE_COVERS={folder.resolve()}")


@graph_app.command("export")
@_errors
def graph_export(
    ctx: typer.Context,
    out: Annotated[Path, typer.Argument(help="Folder for the CSVs (nodes/, relationships/).")],
    shop: Annotated[bool, typer.Option(help="Include the shop's catalog, cards and probable editions (else: graph sync-shop later).")] = False,
):
    """Write Open Library (from the mirror) and the shop as CSVs for `neo4j-admin database import`."""
    from .graph import export

    c = _ctx(ctx)
    mirror = _mirror(c)
    counts = export(mirror.path, out, shop_db=c.settings.db_path if shop else None, progress=typer.echo)
    typer.echo(f"{sum(counts.values()):,} rows in {len(counts)} files; load them with tools/graph/load_neo4j.sh {out}")


def _graph(c: Ctx):
    from .graph import connect

    try:
        return connect(c.settings)
    except (RuntimeError, ImportError) as exc:
        fail(f"{exc} (the driver: pip install 'bookstore[graph]')" if isinstance(exc, ImportError) else str(exc))


@graph_app.command("sync-shop")
@_errors
def graph_sync_shop(ctx: typer.Context):
    """Rewrite the graph's shop layer (books, cards, shelf sections, probable editions, chapters) from the catalog."""
    from .graph import sync_shop

    c = _ctx(ctx)
    g = _graph(c)
    try:
        counts = sync_shop(g, c.settings.db_path)
    finally:
        g.close()
    typer.echo(f"shop layer: {counts['books']} books, {counts['cards']} cards, {counts['sections']} sections, {counts['editions']} edition links, "
               f"{counts.get('chapters', 0)} chapters")


@graph_app.command("schema")
@_errors
def graph_schema(ctx: typer.Context, dims: Annotated[int, typer.Option(help="Embedding dimensions (nomic-embed-text: 768).")] = 768):
    """Create the graph's indexes: lookups, full-text over titles, authors, subjects and publishers, and the vector index."""
    from .graph import create_schema

    g = _graph(_ctx(ctx))
    for name in create_schema(g, dims=dims):
        typer.echo(f"  {name}")
    g.close()


@graph_app.command("embed")
@_errors
def graph_embed(
    ctx: typer.Context,
    min_editions: Annotated[int, typer.Option(help="Also embed every work published in at least this many editions (0: none).")] = 20,
    limit: Annotated[Optional[int], typer.Option(help="At most this many works.")] = None,
):
    """Embed works into the graph's vector index: the shop's, their authors' others, then the most-published."""
    from .ai import AIUnavailable, Ollama
    from .graph import embed_works, works_to_embed

    c = _ctx(ctx)
    mirror, g = _mirror(c), _graph(c)
    ids = works_to_embed(mirror, c.settings.db_path, min_editions=min_editions, limit=limit)
    typer.echo(f"{len(ids):,} works to embed")
    try:
        n = embed_works(g, mirror, Ollama(c.settings), ids,
                        progress=lambda done, total: typer.echo(f"  {done:,}/{total:,}") if done % 5120 < 64 or done == total else None)
    except AIUnavailable as exc:
        fail(str(exc))
    finally:
        g.close()
    typer.echo(f"embedded {n:,} works")


@mirror_app.command("build")
def mirror_build(
    dumps: Annotated[Path, typer.Argument(help="Folder with ol_dump_{authors,works,editions}_*.txt.gz (tools/openlibrary/fetch_dumps.sh).")],
    out: Annotated[Path, typer.Option(help="The mirror file to write.")] = Path("openlibrary.sqlite"),
    jobs: Annotated[int, typer.Option(help="Processes parsing the dumps.")] = 8,
):
    """Build the local Open Library from its data dumps (tens of millions of records: allow an hour or two)."""
    from .enrich.mirror import build

    meta = build(dumps, out, jobs=jobs, progress=typer.echo)
    typer.echo(f"set BOOKSTORE_OPENLIBRARY_MIRROR={out.resolve()}  (dump {meta['dump']}: {int(meta['works']):,} works, "
               f"{int(meta['editions']):,} editions, {int(meta['isbns']):,} ISBNs)")


def _mirror(c: Ctx):
    if c.lookup.mirror is None:
        fail("no mirror: set BOOKSTORE_OPENLIBRARY_MIRROR to a file built by bookstore mirror build")
    return c.lookup.mirror


@mirror_app.command("info")
def mirror_info(ctx: typer.Context, as_json: JsonOption = False):
    """What the mirror holds and which dump it was built from."""
    m = _mirror(_ctx(ctx))
    if as_json:
        emit({"path": str(m.path), **m.meta})
        return
    for key, value in m.meta.items():
        typer.echo(f"  {key:<10}{int(value):,}" if value.isdigit() and key != "schema" else f"  {key:<10}{value}")


@mirror_app.command("search")
def mirror_search(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="Title words (or any words, with --any).")],
    author: Annotated[Optional[str], typer.Option(help="Author, e.g. 'Austen, Jane'.")] = None,
    limit: int = 10,
    as_json: JsonOption = False,
):
    """Works in the mirror by title and author."""
    m = _mirror(_ctx(ctx))
    rows = m.search_works(title, author, limit=limit) or (m.general(f"{title} {author or ''}", limit=limit))
    found = [{"work": f"OL{r['id']}W", "title": r["title"] + (f": {r['subtitle']}" if r["subtitle"] else ""), "authors": r["authors"],
              "year": r["first_publish_year"], "editions": r["edition_count"]} for r in rows]
    if as_json:
        emit(found)
        return
    table(found, [("work", "WORK"), ("title", "TITLE"), ("authors", "AUTHORS"), ("year", "FIRST"), ("editions", "EDITIONS")])


@mirror_app.command("isbn")
def mirror_isbn(ctx: typer.Context, isbn: str, as_json: JsonOption = False):
    """The edition behind an ISBN."""
    m = _mirror(_ctx(ctx))
    isbn13 = isbnlib.normalize(isbn)
    if not isbn13:
        fail(f"not a valid ISBN: {isbn}")
    ed = m.edition_by_isbn(isbn13)
    if ed is None:
        fail(f"the mirror has no edition with ISBN {isbn13}")
    if as_json:
        emit(ed.__dict__)
        return
    for key, value in ed.__dict__.items():
        if value:
            typer.echo(f"  {key:<16}{', '.join(value) if isinstance(value, list) else value}")


@review_app.command("list")
@_errors
def review_list(ctx: typer.Context, status: Annotated[str, typer.Option(help="review, pending, accepted or rejected.")] = "review",
                limit: int = 50, as_json: JsonOption = False):
    """Scans waiting for a decision."""
    c = _ctx(ctx)
    scans = intake.list_scans(c.conn, status=status, limit=limit)
    if as_json:
        emit(scans)
        return
    rows = []
    for s in scans:
        best = (s["candidates"] or [{}])[0]
        rows.append({"id": s["id"], "source": s["source"], "seen": s["parsed"].get("isbn") or " / ".join(x for x in (s["parsed"].get("title"), ", ".join(s["parsed"].get("authors", []))) if x),
                     "best": f"{best.get('title', '')} — {', '.join(best.get('authors') or [])}" if best else "", "score": f"{s['confidence']:.2f}" if s["confidence"] is not None else ""})
    table(rows, [("id", "SCAN"), ("source", "SOURCE"), ("seen", "SCANNED"), ("best", "BEST MATCH"), ("score", "SCORE")])
    counts = intake.counts(c.conn)
    typer.echo(f"\n{counts['review']} in review · {counts['pending']} pending · {counts['accepted']} accepted · {counts['rejected']} rejected")


@review_app.command("show")
@_errors
def review_show(ctx: typer.Context, scan_id: int, as_json: JsonOption = False):
    """One scan: what it saw, the raw record, and its ranked candidates."""
    c = _ctx(ctx)
    scan_ = intake.get_scan(c.conn, scan_id)
    if as_json:
        emit(scan_)
        return
    show_scan(scan_, c.conn)
    for key, value in scan_["parsed"].items():
        typer.echo(f"    {key}: {value}")
    if scan_["raw"] and scan_["raw"].get("text"):
        typer.echo("    card text: " + " / ".join(scan_["raw"]["text"].splitlines()))


@review_app.command("accept")
@_errors
def review_accept(
    ctx: typer.Context,
    scan_id: int,
    candidate: Annotated[Optional[int], typer.Option("--candidate", "-c", help="Which candidate (from `review show`).")] = None,
    title: Annotated[Optional[str], typer.Option(help="Catalog as this title instead of a candidate.")] = None,
    author: Annotated[Optional[list[str]], typer.Option("--author", "-a")] = None,
    isbn: Annotated[Optional[str], typer.Option()] = None,
    receive: Annotated[Optional[int], typer.Option(help="Copies to put into stock (default: what the scan asked for).")] = None,
):
    """Accept a scan into the catalog."""
    c = _ctx(ctx)
    manual = {k: v for k, v in {"title": title, "authors": author, "isbn": isbnlib.normalize(isbn) if isbn else None}.items() if v}
    if isbn and not manual.get("isbn"):
        fail(f"not a valid ISBN: {isbn}")
    result = intake.accept(c.conn, scan_id, candidate=candidate, manual=manual or None, receive=receive)
    typer.echo(f"scan {scan_id} accepted -> book {result['book_id']}")


@review_app.command("bulk")
@_errors
def review_bulk(
    ctx: typer.Context,
    min_score: Annotated[float, typer.Option("--min", help="Accept the best candidate of every scan scoring at least this.")] = 0.75,
    limit: Annotated[Optional[int], typer.Option()] = None,
    apply: Annotated[bool, typer.Option("--apply", help="Accept them (default: only show the plan).")] = False,
):
    """Accept the best candidate of every scan above a score — check the plan first."""
    c = _ctx(ctx)
    plan = intake.accept_best(c.conn, min_score=min_score, limit=limit, apply=apply)
    table([{**p, "authors": ", ".join(p["authors"]), "score": f"{p['score']:.2f}"} for p in plan],
          [("scan_id", "SCAN"), ("scanned", "SCANNED"), ("title", "WILL BE"), ("authors", "BY"), ("score", "SCORE")], empty="nothing at that score")
    typer.echo(f"\naccepted {len(plan)} scan(s)" if apply else f"\n{len(plan)} scan(s) would be accepted; run again with --apply")


@review_app.command("reject")
@_errors
def review_reject(ctx: typer.Context, scan_id: int, note: Annotated[Optional[str], typer.Option()] = None):
    """Set a scan aside (a misread, a duplicate card, not a book)."""
    intake.reject(_ctx(ctx).conn, scan_id, note)
    typer.echo(f"scan {scan_id} rejected")


@review_app.command("retry")
@_errors
def review_retry(ctx: typer.Context, scan_id: int):
    """Match a scan again (after correcting a provider setting, or when it failed offline)."""
    c = _ctx(ctx)
    show_scan(intake.retry(c.conn, c.settings, c.lookup, scan_id), c.conn)


@review_app.command("rematch")
@_errors
def review_rematch(
    ctx: typer.Context,
    model: Annotated[str, typer.Option(help="The Ollama chat model for the second opinion: not the one that read the cards.")] = "qwen2.5:14b",
    scan: Annotated[Optional[list[int]], typer.Option("--scan", help="Only this scan (repeatable).")] = None,
    limit: Annotated[Optional[int], typer.Option(help="At most this many scans this run.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Ask the model, change nothing.")] = False,
    as_json: JsonOption = False,
):
    """Ask a language model which book each card in review names, and accept the ones it and the matcher agree on.

    The model reads the card, its reading is searched beside the card's own, and it picks a candidate or
    none. A scan is accepted only when the model is confident, the matcher agrees with the model's reading
    and still sees the card as typed in the book, and the work was in print by the card's date; the rest
    stay in review with the model's pick first. Needs BOOKSTORE_OLLAMA_URL; the local Open Library makes it
    much faster."""
    from dataclasses import replace

    from .ai import AIUnavailable, Ollama
    from .rematch import rematch

    c = _ctx(ctx)
    try:
        ollama = Ollama(replace(c.settings, chat_model=model))
    except AIUnavailable as exc:
        fail(str(exc))
    if c.lookup.mirror is None:
        typer.secho("no local Open Library (BOOKSTORE_OPENLIBRARY_MIRROR): searching online, one request a second", fg=typer.colors.YELLOW, err=True)

    def progress(n: int, total: int, r: dict) -> None:
        pick = r.get("pick") or {}
        typer.echo(f"  {n:,}/{total:,} scan {r['scan_id']}: {r['decision']}" + (f" — {pick.get('title')}" if pick else "")
                   + (f" ({r['error']})" if r.get("error") else ""), err=True)

    result = rematch(c.conn, c.settings, c.lookup, ollama, scan_ids=scan, limit=limit, apply=not dry_run, progress=progress)
    if as_json:
        emit(result)
        return
    typer.echo(f"{model} on {result['scans']:,} scan(s): {result['accepted']:,} accepted, {result['suggested']:,} with a suggestion, "
               f"{result['none']:,} with no match, {result['failed']:,} failed" + (" (dry run: nothing changed)" if dry_run else ""))


@review_app.command("reopen")
@_errors
def review_reopen(
    ctx: typer.Context,
    scan: Annotated[list[int], typer.Argument(help="The accepted scans to send back to review.")],
    note: Annotated[Optional[str], typer.Option(help="Why: kept as the scan's note.")] = None,
):
    """Send accepted scans back to review, detached from their books: wrong matches, or volumes merged into one
    book. A book with nothing else on it (no other card, copy or scanned text) is removed with it."""
    c = _ctx(ctx)
    for scan_id in scan:
        result = intake.reopen(c.conn, scan_id, note=note)
        typer.echo(f"scan {scan_id}: back in review" + (f"; book {result['deleted_book']} removed (nothing else on it)" if result["deleted_book"] else ""))


@review_app.command("sheet")
@_errors
def review_sheet_cmd(
    ctx: typer.Context,
    out: Annotated[Optional[Path], typer.Option(help="Write here (JSON lines) instead of to the screen.")] = None,
    limit: Annotated[int, typer.Option(help="Candidate works per card.")] = 10,
):
    """Every card in review as a JSON line for an outside reviewer (a person, or a model such as Claude): what the
    card says, the local model's reading and pick, and candidate works with who printed them by the card's date."""
    from .rematch import review_sheet

    c = _ctx(ctx)
    if c.lookup.mirror is None:
        fail("the review sheet needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
    lines = [json.dumps(card, ensure_ascii=False) for card in review_sheet(c.conn, c.lookup.mirror, limit=limit)]
    if out:
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        typer.echo(f"{len(lines):,} card(s) in review written to {out}", err=True)
    else:
        typer.echo("\n".join(lines))


@review_app.command("verdicts")
@_errors
def review_verdicts(
    ctx: typer.Context,
    path: Annotated[Path, typer.Argument(help='JSON lines: {"scan", "decision": match|none|unsure, "work": "OL…W", "confidence", "reason", "book"}.')],
    reviewer: Annotated[str, typer.Option(help="Who decided, as kept with each verdict (e.g. claude-opus-5-5).")],
    resolution: Annotated[str, typer.Option(help="The resolution an accepted scan records.")] = "reviewer",
    apply: Annotated[bool, typer.Option("--apply", help="Write the verdicts; without it, only say what would happen.")] = False,
    as_json: JsonOption = False,
):
    """Apply an outside reviewer's verdicts on the cards in review. A match at high or medium confidence is accepted
    when the work is in the mirror and was in print by the card's date; the rest stay in review, noted."""
    from .rematch import apply_verdicts

    c = _ctx(ctx)
    if c.lookup.mirror is None:
        fail("applying verdicts needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
    verdicts = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    result = apply_verdicts(c.conn, c.lookup.mirror, verdicts, reviewer=reviewer, resolution=resolution, apply=apply)
    if as_json:
        emit(result)
        return
    typer.echo(f"{reviewer} on {len(verdicts):,} card(s): {result['accepted']:,} accepted, {result['suggested']:,} suggested, "
               f"{result['none']:,} with no match, {result['unsure']:,} unsure" + ("" if apply else " (dry run: pass --apply to write)"))
    for line in result["problems"]:
        typer.echo(f"  {line}")


# -- search ----------------------------------------------------------------------------------------
SortChoice = Enum("SortChoice", {s: s for s in search.SORTS}, type=str)
GroupChoice = Enum("GroupChoice", {g: g for g in search.GROUPS}, type=str)


@app.command("search")
@_errors
def search_cmd(
    ctx: typer.Context,
    query: Annotated[Optional[list[str]], typer.Argument(
        help="Words, or prefixes: author: subject: tag: isbn: in: year:1900-1950 value:5-20 status:in_stock. None: every book")] = None,
    in_stock: Annotated[bool, typer.Option("--in-stock", help="Only books with a copy in stock.")] = False,
    sort: Annotated[Optional[SortChoice], typer.Option(help="Default: relevance with words, value with value:, else title.")] = None,
    desc: Annotated[Optional[bool], typer.Option("--desc/--asc", help="Sort direction (default: desc for value and added).")] = None,
    group: Annotated[Optional[GroupChoice], typer.Option(help="Group the list; a book is listed under each of its authors or sections.")] = None,
    limit: int = 25,
    as_json: JsonOption = False,
):
    """Find books in the catalog (typos forgiven), or list it sorted and grouped."""
    c = _ctx(ctx)
    q = search.parse(" ".join(query or []), in_stock=in_stock or None)
    q.limit, q.sort, q.group = limit, sort and sort.value, group and group.value
    q.order = None if desc is None else "desc" if desc else "asc"
    result = search.search(c.conn, q)
    if as_json:
        emit(result)
        return
    rows = [{**i, "authors": ", ".join(i["authors"]), "price": fmt_money(i["price_from"], c.settings.currency) if i["price_from"] is not None else "",
             "value": fmt_money(i["value_cents"], c.settings.currency) if i["value_cents"] and i["value_basis"] != "similar" else "",
             "total": fmt_money(i["total_cents"], c.settings.currency) if i["total_cents"] is not None else "",
             "where": ", ".join(i["locations"])} for i in result["items"]]
    columns = [("id", "ID"), ("title", "TITLE"), ("authors", "AUTHORS"), ("published_year", "YEAR"), ("value", "VALUE"),
               ("total", "TOTAL"), ("in_stock", "STOCK"), ("price", "FROM"), ("where", "SHELF")]
    table(rows, ([("group_label", group.value.upper())] if group else []) + columns, empty="no matches")
    listed = f" ({result['total']} listings)" if result["total"] != result["books"] else ""
    typer.echo(f"\n{result['books']} book(s){listed}, by {result['sort']}" + (" (closest spellings — nothing matched exactly)" if result["fuzzy"] else ""))


# -- stock -----------------------------------------------------------------------------------------
@app.command()
@_errors
def receive(
    ctx: typer.Context,
    book_id: int,
    quantity: Annotated[int, typer.Option("--qty", "-n")] = 1,
    price: Annotated[Optional[str], typer.Option()] = None,
    cost: Annotated[Optional[str], typer.Option()] = None,
    condition: Annotated[str, typer.Option()] = "good",
    location: Annotated[Optional[str], typer.Option()] = None,
    notes: Annotated[Optional[str], typer.Option()] = None,
):
    """Put copies of a catalogued book into stock."""
    copies = inventory.receive(_ctx(ctx).conn, book_id, quantity=quantity, condition=condition, price_cents=money(price, "price"),
                               cost_cents=money(cost, "cost"), location=location, notes=notes)
    typer.echo("received " + ", ".join(cp["sku"] for cp in copies))


@app.command()
@_errors
def copies(
    ctx: typer.Context,
    status: Annotated[Optional[str], typer.Option(help="in_stock, reserved, sold or withdrawn.")] = None,
    location: Annotated[Optional[str], typer.Option()] = None,
    book: Annotated[Optional[int], typer.Option()] = None,
    limit: int = 100,
    as_json: JsonOption = False,
):
    """List copies."""
    c = _ctx(ctx)
    items = inventory.list_copies(c.conn, book_id=book, status=status, location=location, limit=limit)
    if as_json:
        emit(items)
        return
    table([{**i, "price": fmt_money(i["price_cents"], c.settings.currency)} for i in items],
          [("sku", "SKU"), ("title", "TITLE"), ("status", "STATUS"), ("condition", "CONDITION"), ("price", "PRICE"), ("location", "LOCATION")])


@app.command()
@_errors
def sell(ctx: typer.Context, sku: str, price: Annotated[Optional[str], typer.Option(help="Sale price (default: the ticket price).")] = None,
         channel: Annotated[str, typer.Option(help="store, online, fair …")] = "store"):
    """Record a sale."""
    c = _ctx(ctx)
    copy = inventory.sell(c.conn, sku, price_cents=money(price, "price"), channel=channel)
    sale = c.conn.execute("SELECT price_cents FROM sales WHERE copy_id = ? ORDER BY id DESC LIMIT 1", (copy["id"],)).fetchone()
    typer.echo(f"sold {copy['sku']} ({copy['title']}) for {fmt_money(sale['price_cents'], c.settings.currency)}")


@app.command("return")
@_errors
def return_cmd(ctx: typer.Context, sku: str):
    """Take a sold copy back into stock."""
    copy = inventory.return_sale(_ctx(ctx).conn, sku)
    typer.echo(f"{copy['sku']} is back in stock")


@app.command()
@_errors
def move(ctx: typer.Context, sku: str, location: str):
    """Shelve a copy somewhere (a path such as Fiction/British/A-F)."""
    copy = inventory.move(_ctx(ctx).conn, sku, location)
    typer.echo(f"{copy['sku']} -> {copy['location']}")


@app.command()
@_errors
def price(ctx: typer.Context, sku: str, amount: str):
    """Reprice a copy."""
    c = _ctx(ctx)
    copy = inventory.set_price(c.conn, sku, money(amount, "price"))
    typer.echo(f"{copy['sku']} now {fmt_money(copy['price_cents'], c.settings.currency)}")


@app.command()
@_errors
def withdraw(ctx: typer.Context, sku: str, reason: Annotated[str, typer.Option(help="damaged, lost, donated …")]):
    """Take a copy out of stock for good."""
    copy = inventory.withdraw(_ctx(ctx).conn, sku, reason)
    typer.echo(f"{copy['sku']} withdrawn: {reason}")


@app.command()
@_errors
def history(ctx: typer.Context, book: Annotated[Optional[int], typer.Option()] = None, sku: Annotated[Optional[str], typer.Option()] = None,
            limit: int = 50, as_json: JsonOption = False):
    """The audit trail: every receipt, move, price change, sale and edit."""
    events = inventory.history(_ctx(ctx).conn, book_id=book, copy=sku, limit=limit)
    if as_json:
        emit(events)
        return
    table([{**e, "detail": ", ".join(f"{k}={v}" for k, v in e["detail"].items())} for e in events],
          [("at", "WHEN"), ("kind", "EVENT"), ("book_id", "BOOK"), ("detail", "DETAIL")])


# -- organization ----------------------------------------------------------------------------------
@app.command()
@_errors
def tag(ctx: typer.Context, book_id: int, tags: list[str], remove: Annotated[bool, typer.Option("--remove", help="Remove these tags instead.")] = False):
    """Tag a book (signed, first-edition, staff-pick …)."""
    c = _ctx(ctx)
    result = organize.untag(c.conn, book_id, *tags) if remove else organize.tag(c.conn, book_id, *tags)
    typer.echo(f"book {book_id}: {', '.join(result) or '(no tags)'}")


@app.command()
@_errors
def locations(ctx: typer.Context, as_json: JsonOption = False):
    """The shelf tree with in-stock counts."""
    items = organize.locations(_ctx(ctx).conn)
    if as_json:
        emit(items)
        return
    for loc in items:
        typer.echo(f"{'  ' * loc['depth']}{loc['name']}  ({loc['in_stock']})")
    if not items:
        typer.echo("(no locations yet: `bookstore move SKU Fiction/British` creates them)")


@app.command()
@_errors
def shelve(ctx: typer.Context, apply: Annotated[bool, typer.Option("--apply", help="Move the copies (default: only show the plan).")] = False,
           root: Annotated[str, typer.Option(help="Put sections under this path, e.g. Main Floor.")] = "",
           all_copies: Annotated[bool, typer.Option("--all", help="Re-shelve shelved copies too.")] = False):
    """Suggest (or apply) a section for each unshelved copy from its subjects."""
    c = _ctx(ctx)
    plan = organize.shelving_plan(c.conn, root=root, only_unshelved=not all_copies)
    table(plan, [("sku", "SKU"), ("title", "TITLE"), ("from", "FROM"), ("to", "TO")], empty="nothing to shelve")
    if apply and plan:
        typer.echo(f"moved {organize.apply_plan(c.conn, plan)} copies")
    elif plan:
        typer.echo("\nrun again with --apply to move them")


@collection_app.command("create")
@_errors
def collection_create(ctx: typer.Context, name: str, description: Annotated[Optional[str], typer.Option()] = None):
    organize.create_collection(_ctx(ctx).conn, name, description)
    typer.echo(f"collection {name!r} ready")


@collection_app.command("add")
@_errors
def collection_add(ctx: typer.Context, name: str, book_ids: list[int]):
    coll = organize.add_to_collection(_ctx(ctx).conn, name, *book_ids)
    typer.echo(f"{name}: {len(coll['books'])} book(s)")


@collection_app.command("remove")
@_errors
def collection_remove(ctx: typer.Context, name: str, book_ids: list[int]):
    coll = organize.remove_from_collection(_ctx(ctx).conn, name, *book_ids)
    typer.echo(f"{name}: {len(coll['books'])} book(s)")


@collection_app.command("show")
@_errors
def collection_show(ctx: typer.Context, name: Annotated[Optional[str], typer.Argument()] = None):
    c = _ctx(ctx)
    if name is None:
        table(organize.collections(c.conn), [("name", "COLLECTION"), ("books", "BOOKS"), ("description", "DESCRIPTION")], empty="no collections")
        return
    coll = organize.collection(c.conn, name)
    typer.secho(coll["name"], bold=True)
    table(coll["books"], [("id", "ID"), ("title", "TITLE")], empty="  (empty)")


@app.command()
@_errors
def dupes(ctx: typer.Context, merge: Annotated[Optional[tuple[int, int]], typer.Option(help="KEEP DROP: fold the second book into the first.")] = None):
    """Find probable duplicate books, and merge them."""
    c = _ctx(ctx)
    if merge:
        book = catalog.merge_books(c.conn, merge[0], merge[1])
        typer.echo(f"merged {merge[1]} into {merge[0]}: {book['title']}")
        return
    groups = catalog.duplicates(c.conn)
    for group in groups:
        typer.echo(" = ".join(f"[{b['id']}] {b['title']} ({', '.join(b['authors'])}; {b['isbn13'] or 'no isbn'}; {b['stock']['in_stock']} in stock)" for b in group))
    typer.echo(f"{len(groups)} group(s)" + (" — merge with: bookstore dupes --merge KEEP DROP" if groups else ""))


# -- reports and exports ---------------------------------------------------------------------------
@report_app.command("summary")
@_errors
def report_summary(ctx: typer.Context, as_json: JsonOption = False):
    """Stock, value, sales, intake and catalog quality at a glance."""
    c = _ctx(ctx)
    s = analytics.summary(c.conn)
    if as_json:
        emit(s)
        return
    m = lambda v: fmt_money(v, c.settings.currency)  # noqa: E731
    cp, sv, sa, sc, q = s["copies"], s["stock_value"], s["sales"], s["scans"], s["quality"]
    typer.echo(f"catalog   {s['books']} books by {s['authors']} authors")
    typer.echo(f"stock     {cp['in_stock']} in stock · {cp['reserved']} reserved · {cp['sold']} sold · {cp['withdrawn']} withdrawn")
    typer.echo(f"value     {m(sv['retail_cents'])} retail · {m(sv['cost_cents'])} cost · {sv['unpriced_copies']} unpriced"
               + (f" · avg {s['average_days_in_stock']} days on the shelf" if s["average_days_in_stock"] is not None else ""))
    typer.echo(f"sales     {sa['units']} units · {m(sa['revenue_cents'])} revenue · {m(sa['margin_cents'])} margin on {sa['units_with_cost']} costed")
    typer.echo(f"intake    {sc['pending']} pending · {sc['review']} in review · {sc['accepted']} accepted · {sc['rejected']} rejected")
    mk = s["market"]
    typer.echo(f"market    {mk['books_valued']} books valued, {mk['priced_by_market']} from market prices · {m(mk['value_cents'])} estimated "
               f"+ {m(mk['base_cents'])} base each = {m(mk['total_cents'])} total (one copy each) · {m(mk['in_stock_total_cents'])} "
               f"for the copies in stock")
    typer.echo("quality   " + " · ".join(f"{v} {k.replace('_', ' ')}" for k, v in q.items()))


@report_app.command("by")
@_errors
def report_by(ctx: typer.Context, dimension: Annotated[str, typer.Argument(help=", ".join(analytics.BREAKDOWNS))], limit: int = 25, as_json: JsonOption = False):
    """Titles, stock, value and sales grouped by subject, author, location …"""
    c = _ctx(ctx)
    try:
        rows = analytics.breakdown(c.conn, dimension, limit=limit)
    except ValueError as exc:
        fail(str(exc))
    if as_json:
        emit(rows)
        return
    table([{**r, "value": fmt_money(r["retail_cents"], c.settings.currency), "market": fmt_money(r["value_cents"], c.settings.currency),
            "total": fmt_money(r["total_cents"], c.settings.currency)} for r in rows],
          [("key", dimension.upper()), ("titles", "TITLES"), ("in_stock", "IN STOCK"), ("value", "VALUE"), ("sold", "SOLD"),
           ("market", "MARKET VALUE"), ("total", "TOTAL")])


@report_app.command("sales")
@_errors
def report_sales(ctx: typer.Context, period: Annotated[str, typer.Option(help="day, week, month or year.")] = "month", as_json: JsonOption = False):
    """Units, revenue and margin per period."""
    c = _ctx(ctx)
    rows = analytics.sales_by_period(c.conn, period=period)
    if as_json:
        emit(rows)
        return
    table([{**r, "revenue": fmt_money(r["revenue_cents"], c.settings.currency), "margin": fmt_money(r["margin_cents"], c.settings.currency)} for r in rows],
          [("period", period.upper()), ("units", "UNITS"), ("revenue", "REVENUE"), ("margin", "MARGIN")], empty="no sales yet")


@report_app.command("aging")
@_errors
def report_aging(ctx: typer.Context, slow: Annotated[Optional[int], typer.Option(help="List copies older than this many days.")] = None, as_json: JsonOption = False):
    """How long stock has been on the shelf (and, with --slow, which copies)."""
    c = _ctx(ctx)
    rows = analytics.slow_movers(c.conn, days=slow) if slow else analytics.aging(c.conn)
    if as_json:
        emit(rows)
        return
    if slow:
        table(rows, [("sku", "SKU"), ("title", "TITLE"), ("days", "DAYS"), ("location", "LOCATION")], empty="nothing that old")
    else:
        table([{**r, "value": fmt_money(r["retail_cents"], c.settings.currency)} for r in rows], [("bucket", "AGE"), ("copies", "COPIES"), ("value", "VALUE")])


@app.command()
@_errors
def export(ctx: typer.Context, kind: Annotated[str, typer.Argument(help="books or copies")],
           out: Annotated[Optional[Path], typer.Option("--out", "-o", help="File to write (default: standard output).")] = None,
           status: Annotated[Optional[str], typer.Option(help="copies only: one status.")] = None):
    """Export the catalog or the copies as CSV."""
    c = _ctx(ctx)
    if kind not in ("books", "copies"):
        fail("export books or copies")
    handle = open(out, "w", newline="", encoding="utf-8") if out else sys.stdout
    try:
        count = transfer.export_books(c.conn, handle) if kind == "books" else transfer.export_copies(c.conn, handle, status=status)
    finally:
        if out:
            handle.close()
    if out:
        typer.echo(f"wrote {count} {kind} to {out}")


@app.command()
@_errors
def reindex(ctx: typer.Context):
    """Rebuild the full-text search index."""
    typer.echo(f"indexed {catalog.reindex_all(_ctx(ctx).conn)} books")


# -- text from inside the books (ocrmd) ------------------------------------------------------------
@text_app.command("import")
@_errors
def text_import(
    ctx: typer.Context,
    path: Annotated[Optional[Path], typer.Argument(help="An ocrmd export (`ocrmd export --format json` or jsonl), or its folder.")] = None,
    doc: Annotated[Optional[str], typer.Option("--doc", help="An ocrmd document slug, found under BOOKSTORE_OCRMD_ROOT/export/.")] = None,
    book: Annotated[Optional[int], typer.Option("--book", help=f"The book these pages are from (its id in {NAME}).")] = None,
    isbn: Annotated[Optional[str], typer.Option("--isbn", help="Or the book's ISBN.")] = None,
    create: Annotated[bool, typer.Option("--create", help="No such book yet: create it through intake from the document's title, author and ISBN.")] = False,
):
    """Attach a book's scanned pages from ocrmd: chapters, full-text search, the copyright page as edition evidence."""
    c = _ctx(ctx)
    if path is None:
        if not doc:
            fail("name an export file, or --doc SLUG with BOOKSTORE_OCRMD_ROOT set")
        if c.settings.ocrmd_root is None:
            fail("--doc needs BOOKSTORE_OCRMD_ROOT (ocrmd's root folder)")
        path = booktext.export_path(c.settings.ocrmd_root, doc)
    document = booktext.read_export(path)
    try:
        book_id = booktext.resolve_book(c.conn, document, book_id=book, isbn=isbn)
    except booktext.BookTextError:
        if not create:
            raise
        meta = document.meta
        authors = meta.get("author") or []
        obs = Observation(source="ocrmd", source_ref=document.slug, title=meta.get("title"),
                          authors=[authors] if isinstance(authors, str) else list(authors),
                          isbn=isbnlib.to_isbn13(str(isbn or meta.get("isbn") or "")) or None,
                          publisher=meta.get("publisher"), year=int(meta["year"]) if str(meta.get("year") or "").isdigit() else None,
                          raw={"ocrmd": {"document": document.slug, "meta": meta}})
        if not (obs.isbn or obs.title):
            fail("--create needs the export to name a title or an ISBN (ocrmd's document.yaml)")
        scan = intake.ingest(c.conn, c.settings, c.lookup, obs)
        if not scan.get("book_id"):
            fail(f"scan {scan['id']} for {document.slug!r} waits for review ({scan['status']}): accept it "
                 f"(bookstore review accept {scan['id']}), then import again")
        book_id = int(scan["book_id"])
        typer.echo(f"created book {book_id} through intake (scan {scan['id']})")
    result = booktext.attach(c.conn, book_id, document)
    title = (catalog.get_book(c.conn, book_id) or {}).get("title")
    typer.echo(f"attached {result['pages']} page(s) of {document.slug!r} to book {book_id}: {title}; {result['chapters']} chapter(s)"
               + (f"; ISBN printed in the copy: {', '.join(result['printed_isbns'])}" if result["printed_isbns"] else ""))
    if c.lookup.mirror is not None:
        changed = editions.enrich_book(c.conn, c.lookup.mirror, book_id)
        if changed.get("probable_edition"):
            typer.echo(f"  probable edition {changed['probable_edition'].rsplit('/', 1)[-1]}"
                       + (f", ISBN {changed['probable_isbn']}" if changed.get("probable_isbn") else "") + " — confirm it on the book's page")


@text_app.command("show")
@_errors
def text_show(ctx: typer.Context, book_id: int, as_json: JsonOption = False):
    """A book's scanned documents: chapters with their pages, and what its copyright page says."""
    c = _ctx(ctx)
    if catalog.get_book(c.conn, book_id) is None:
        fail(f"no book {book_id}")
    data = booktext.contents(c.conn, book_id)
    if as_json:
        emit(data)
        return
    if not data["documents"]:
        typer.echo("no text from inside this book yet (bookstore text import)")
    for doc in data["documents"]:
        statuses = ", ".join(f"{n} {s}" for s, n in sorted(doc["statuses"].items()))
        typer.secho(f"{doc['document']} — {doc['pages']} page(s): {statuses}", bold=True)
        for ch in doc["chapters"]:
            span = f"p. {ch['first_label']}–{ch['last_label']}" if ch["first_label"] else f"pages {ch['first_sequence']}–{ch['last_sequence']}"
            typer.echo(f"  {ch['ordinal']:>3}  {ch['title'][:70]:<70} {span:<16} {ch['words']:>7} words")
        f = doc["facts"]
        for label, value in (("ISBN printed", ", ".join(e["isbn13"] + (f" ({e['qualifier']})" if e.get("qualifier") else "") for e in f.get("isbns", []))),
                             ("ISBN, unchecked", ", ".join(e["isbn13"] for e in f.get("unchecked_isbns", []))),
                             ("copyright", ", ".join(str(y) for y in f.get("copyright_years", []))),
                             ("edition", "; ".join(f.get("editions", []))), ("printing", f.get("printing")),
                             ("LCCN", f.get("lccn")), ("printed in", f.get("printed_in"))):
            if value:
                typer.echo(f"  {label:<16}{value}")


@text_app.command("read")
@_errors
def text_read(
    ctx: typer.Context, book_id: int,
    chapter: Annotated[Optional[int], typer.Option(help="A chapter's number, as `text show` lists it.")] = None,
    start: Annotated[Optional[int], typer.Option(help="First page (sequence).")] = None,
    end: Annotated[Optional[int], typer.Option(help="Last page (sequence).")] = None,
):
    """Print a run of a book's pages (at most 20)."""
    c = _ctx(ctx)
    data = booktext.read_pages(c.conn, book_id, chapter=chapter, start=start, end=end)
    for p in data["items"]:
        typer.secho(f"— page {p['sequence']}" + (f" (p. {p['page_label']})" if p["page_label"] else "")
                    + (f" · {p['chapter']}" if p["chapter"] else "") + f" · {p['status']}", dim=True)
        typer.echo(p["text"] + "\n")
    if data["more_from"] is not None:
        typer.echo(f"(more from page {data['more_from']}: --start {data['more_from']})")


@text_app.command("search")
@_errors
def text_search(
    ctx: typer.Context, words: Annotated[list[str], typer.Argument(help="Words to find inside the books.")],
    book: Annotated[Optional[int], typer.Option(help="Only inside this book.")] = None,
    meaning: Annotated[bool, typer.Option("--meaning", help="By meaning (needs BOOKSTORE_OLLAMA_URL and `bookstore embed`).")] = False,
    limit: int = 20, as_json: JsonOption = False,
):
    """Find pages inside the books."""
    c = _ctx(ctx)
    query = " ".join(words)
    if meaning:
        from .ai import AIUnavailable, Ollama, semantic_inside

        try:
            items = semantic_inside(c.conn, Ollama(c.settings), query, limit=limit, book_id=book)
        except AIUnavailable as exc:
            fail(str(exc))
        hits = [{**i, "snippet": i["excerpt"]} for i in items]
    else:
        hits = booktext.search_inside(c.conn, query, book_id=book, limit=limit)["items"]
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


@text_app.command("remove")
@_errors
def text_remove(ctx: typer.Context, book_id: int, document: str):
    """Detach a scanned document (its pages, chapters and embeddings) from a book."""
    booktext.detach(_ctx(ctx).conn, book_id, document)
    typer.echo(f"removed {document!r} from book {book_id}")


if __name__ == "__main__":  # pragma: no cover
    app()


# ---------------------------------------------------------------- market

@market_app.command("collect")
@_errors
def market_collect(
    ctx: typer.Context,
    book: Annotated[Optional[list[int]], typer.Option("--book", help="Only this book (repeatable).")] = None,
    limit: Annotated[Optional[int], typer.Option(help="Ask at most this many questions this run (the rest wait for the next).")] = None,
    refresh: Annotated[bool, typer.Option("--refresh", help="Ask again even about prices younger than BOOKSTORE_MARKET_MAX_AGE_DAYS.")] = False,
    deeper: Annotated[bool, typer.Option("--deeper", help="For books with no used price yet, also ask about up to 8 more editions of "
                                                          "their work (needs the Open Library mirror).")] = False,
    as_json: JsonOption = False,
):
    """Ask the market sources what copies of the catalog's books sell for, keep the prices, and value every book.

    Each ISBN is asked once per source and run (about one a second for Better World Books); a run can be
    stopped and started again, and it skips what was asked recently."""
    c = _ctx(ctx)
    source = market.Market(c.settings, client=c.lookup.client)
    for reason in source.unavailable():
        typer.secho(reason, fg=typer.colors.YELLOW, err=True)
    if not source.sources:
        fail("no market source to ask (BOOKSTORE_MARKET_SOURCES)")

    def progress(n: int, total: int) -> None:
        if n % 100 == 0 or n == total:
            typer.echo(f"  {n:,}/{total:,} asked", err=True)

    if deeper and c.lookup.mirror is None:
        fail("--deeper needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
    result = market.collect(c.conn, source, book_ids=book, mirror=c.lookup.mirror, refresh=refresh, deeper=deeper, limit=limit,
                            progress=progress)
    if as_json:
        emit(result)
        return
    typer.echo(f"asked {result['asked']:,} ({', '.join(result['sources'])}): {result['found']:,} with a price · "
               f"{result['fresh']:,} recent enough to skip · {result['waiting']:,} left for the next run")
    typer.echo(f"valued {result['valued']:,} book(s): " + ", ".join(f"{n:,} {basis}" for basis, n in sorted(result["by_basis"].items()))
               + f" · {result['rarity']['rare']:,} read rare, {result['rarity']['scarce']:,} scarce")
    for error in result["errors"]:
        typer.secho(f"  {error}", fg=typer.colors.YELLOW, err=True)


@market_app.command("value")
@_errors
def market_value(ctx: typer.Context):
    """Value every book again from the prices already kept (no network)."""
    c = _ctx(ctx)
    result = market.value_books(c.conn, currency=c.settings.currency, base_cents=c.settings.base_price_cents)
    typer.echo(f"valued {result['valued']:,} book(s): " + ", ".join(f"{n:,} {basis}" for basis, n in sorted(result["by_basis"].items()))
               + f" · {result['rarity']['rare']:,} read rare, {result['rarity']['scarce']:,} scarce")


@market_app.command("show")
@_errors
def market_show(ctx: typer.Context, book_id: int, as_json: JsonOption = False):
    """A book's estimated value, how it was reached, and the market's latest prices for it."""
    c = _ctx(ctx)
    book = catalog.get_book(c.conn, book_id)
    if book is None:
        fail(f"no book {book_id}")
    data = market.book_market(c.conn, book_id)
    if as_json:
        emit(data)
        return
    m = lambda v: fmt_money(v, c.settings.currency)  # noqa: E731
    typer.secho(book["title"], bold=True)
    value = data["value"]
    if value:
        spread = f" (range {m(value['low_cents'])}–{m(value['high_cents'])})" if value["low_cents"] != value["high_cents"] else ""
        typer.echo(f"value     {m(value['value_cents'])}{spread} · {value['basis']} · {value['confidence']} confidence")
        typer.echo(f"          {value['explanation']}")
        typer.echo(f"total     {m(value['total_cents'])} = base price {m(value['base_cents'])} + value {m(value['value_cents'])}")
    else:
        typer.echo("value     none yet (bookstore market collect)")
    if data["card"]:
        typer.echo(f"card      list price {m(data['card']['list_price_cents'])}" + (f", received {data['card']['received']}" if data["card"]["received"] else ""))
    table([{"source": q["source_name"], "isbn": q["isbn13"] or q["query"], "relation": q["relation"],
            "used": f"{m(q['used_cents'])} ×{q['used_offers']}" if q["used_cents"] else "",
            "new": f"{m(q['new_cents'])} ×{q['new_offers']}" if q["new_cents"] else "",
            "market": m(q["market_cents"]) if q["market_cents"] else "", "asked": q["fetched_at"][:10]} for q in data["quotes"]],
          [("source", "Source"), ("isbn", "ISBN / search"), ("relation", "Is"), ("used", "Used"), ("new", "New"),
           ("market", "Market"), ("asked", "Asked")], empty="no prices asked for yet")


@market_app.command("summary")
@_errors
def market_summary(ctx: typer.Context, top: int = 20, as_json: JsonOption = False):
    """The catalog on the open market: what is valued and how, what each source priced, and the books worth most."""
    c = _ctx(ctx)
    data = market.summary(c.conn, top=top)
    if as_json:
        emit(data)
        return
    m = lambda v: fmt_money(v, c.settings.currency)  # noqa: E731
    typer.echo(f"total     {m(data['total_cents'])} for one copy of each: {m(data['value_cents'])} estimated + "
               f"{m(data['base_total_cents'])} in base prices ({m(data['base_cents'])} a book)")
    typer.echo(f"valued    {data['valued']:,} of {data['books']:,} books · {m(data['value_cents'])} estimated, one copy each"
               + (f" · median {m(data['median_cents'])} where the market priced it" if data["median_cents"] else ""))
    typer.echo("basis     " + " · ".join(f"{v['books']:,} {k}" for k, v in sorted(data["by_basis"].items())))
    typer.echo("confidence " + " · ".join(f"{n:,} {k}" for k, n in sorted(data["by_confidence"].items())))
    for s in data["sources"]:
        typer.echo(f"source    {s['name']}: asked about {s['asked']:,}, priced {s['found']:,}, last asked {(s['last_fetched'] or '')[:10]}")
    table([{"id": b["book_id"], "title": b["title"], "value": m(b["value_cents"]), "basis": b["basis"], "confidence": b["confidence"]}
           for b in data["top"]], [("id", "Book"), ("title", "Title"), ("value", "Value"), ("basis", "Basis"), ("confidence", "Confidence")],
          empty="nothing valued from market prices yet")
    typer.echo(f"rarity    {data['rarity']['rare']:,} read rare, {data['rarity']['scarce']:,} scarce (bookstore market rare)")


@market_app.command("rare")
@_errors
def market_rare(ctx: typer.Context, limit: int = 30, level: Annotated[Optional[str], typer.Option(help="Only rare, or only scarce.")] = None,
                as_json: JsonOption = False):
    """The books that read rare or scarce, highest score first, with the signs behind each: worth a closer
    look before pricing (signs, not an appraisal)."""
    from . import rarity

    c = _ctx(ctx)
    if level not in (None, *rarity.LEVELS):
        fail(f"--level is one of: {', '.join(rarity.LEVELS)}")
    books = rarity.rarest(c.conn, limit=limit, level=level)
    if as_json:
        emit(books)
        return
    m = lambda v: fmt_money(v, c.settings.currency) if v else ""  # noqa: E731
    table([{"id": b["book_id"], "title": b["title"], "author": ", ".join(b["authors"][:2]), "year": b["published_year"] or "",
            "level": b["level"], "score": b["score"], "value": m(b["value_cents"]) if b["basis"] != "similar" else "",
            "asking": m(b["asking_cents"]), "signs": "; ".join(s["text"] for s in b["signals"])} for b in books],
          [("id", "Book"), ("title", "Title"), ("author", "Author"), ("year", "Year"), ("level", "Level"), ("score", "Score"),
           ("value", "Value"), ("asking", "Asking"), ("signs", "Signs")], empty="nothing reads rare yet (bookstore market value)")
