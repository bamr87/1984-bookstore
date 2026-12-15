"""``bookstore market``: the open market: prices for the catalog's ISBNs, an estimated retail value for
every book, and the books that read rare."""

from __future__ import annotations

from typing import Annotated, Optional

import typer
from django_typer.management import Typer

from ....catalog.services import get_book
from ....conf import current
from ....core.money import fmt as fmt_money
from ....library.cli import day, emit, fail, table
from ... import rarity
from ... import services as market

app = Typer(help="The open market: prices for the catalog's ISBNs, and an estimated retail value for every book.", no_args_is_help=True)

JsonOption = Annotated[bool, typer.Option("--json", help="Print JSON instead of a table.")]


def _by_basis(result: dict) -> str:
    return (", ".join(f"{n:,} {basis}" for basis, n in sorted(result["by_basis"].items()))
            + f" · {result['rarity']['rare']:,} read rare, {result['rarity']['scarce']:,} scarce")


@app.command("collect")
def collect(
    book: Annotated[Optional[list[int]], typer.Option("--book", help="Only this book (repeatable).")] = None,
    limit: Annotated[Optional[int], typer.Option(help="Ask at most this many questions this run (the rest wait for the next).")] = None,
    refresh: Annotated[bool, typer.Option("--refresh", help="Ask again even about prices younger than BOOKSTORE_MARKET_MAX_AGE_DAYS.")] = False,
    deeper: Annotated[bool, typer.Option("--deeper", help="For books with no used price yet, also ask about up to 8 more editions of "
                                                          "their work (needs the Open Library mirror).")] = False,
    offline: Annotated[bool, typer.Option("--offline", help="Make no network requests (nothing is asked).")] = False,
    as_json: JsonOption = False,
) -> None:
    """Ask the market sources what copies of the catalog's books sell for, keep the prices, and value every book.

    Each ISBN is asked once per source and run (about one a second for Better World Books); a run can be
    stopped and started again, and it skips what was asked recently."""
    settings = current()
    if offline:
        settings = settings.override(offline=True)
    source = market.open_market(settings)
    try:
        for reason in source.unavailable():
            typer.secho(reason, fg=typer.colors.YELLOW, err=True)
        if not source.sources:
            fail("no market source to ask (BOOKSTORE_MARKET_SOURCES)")
        mirror = market.open_mirror(settings)
        if deeper and mirror is None:
            fail("--deeper needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")

        def progress(n: int, total: int) -> None:
            if n % 100 == 0 or n == total:
                typer.echo(f"  {n:,}/{total:,} asked", err=True)

        try:
            result = market.collect(source, book_ids=book, mirror=mirror, refresh=refresh, deeper=deeper, limit=limit, progress=progress)
        except market.MarketError as exc:
            fail(str(exc))
    finally:
        source.close()
    if as_json:
        emit(result)
        return
    typer.echo(f"asked {result['asked']:,} ({', '.join(result['sources'])}): {result['found']:,} with a price · "
               f"{result['fresh']:,} recent enough to skip · {result['waiting']:,} left for the next run")
    typer.echo(f"valued {result['valued']:,} book(s): " + _by_basis(result))
    for error in result["errors"]:
        typer.secho(f"  {error}", fg=typer.colors.YELLOW, err=True)


@app.command("value")
def value() -> None:
    """Value every book again from the prices already kept (no network)."""
    settings = current()
    result = market.value_books(currency=settings.currency, base_cents=settings.base_price_cents)
    typer.echo(f"valued {result['valued']:,} book(s): " + _by_basis(result))


@app.command("show")
def show(book_id: int, as_json: JsonOption = False) -> None:
    """A book's estimated value, how it was reached, and the market's latest prices for it."""
    currency = current().currency
    book = get_book(book_id)
    if book is None:
        fail(f"no book {book_id}")
    data = market.book_market(book_id)
    if as_json:
        emit(data)
        return
    m = lambda v: fmt_money(v, currency)  # noqa: E731
    typer.secho(book["title"], bold=True)
    found = data["value"]
    if found:
        spread = f" (range {m(found['low_cents'])}–{m(found['high_cents'])})" if found["low_cents"] != found["high_cents"] else ""
        typer.echo(f"value     {m(found['value_cents'])}{spread} · {found['basis']} · {found['confidence']} confidence")
        typer.echo(f"          {found['explanation']}")
        typer.echo(f"total     {m(found['total_cents'])} = base price {m(found['base_cents'])} + value {m(found['value_cents'])}")
    else:
        typer.echo("value     none yet (bookstore market collect)")
    if data["card"]:
        typer.echo(f"card      list price {m(data['card']['list_price_cents'])}" + (f", received {data['card']['received']}" if data["card"]["received"] else ""))
    table([{"source": q["source_name"], "isbn": q["isbn13"] or q["query"], "relation": q["relation"],
            "used": f"{m(q['used_cents'])} ×{q['used_offers']}" if q["used_cents"] else "",
            "new": f"{m(q['new_cents'])} ×{q['new_offers']}" if q["new_cents"] else "",
            "market": m(q["market_cents"]) if q["market_cents"] else "", "asked": day(q["fetched_at"])} for q in data["quotes"]],
          [("source", "Source"), ("isbn", "ISBN / search"), ("relation", "Is"), ("used", "Used"), ("new", "New"),
           ("market", "Market"), ("asked", "Asked")], empty="no prices asked for yet")


@app.command("summary")
def summary(top: Annotated[int, typer.Option(help="How many of the books worth most to list.", min=1, max=500)] = 20,
            as_json: JsonOption = False) -> None:
    """The catalog on the open market: what is valued and how, what each source priced, and the books worth most."""
    currency = current().currency
    data = market.summary(top=top)
    if as_json:
        emit(data)
        return
    m = lambda v: fmt_money(v, currency)  # noqa: E731
    typer.echo(f"total     {m(data['total_cents'])} for one copy of each: {m(data['value_cents'])} estimated + "
               f"{m(data['base_total_cents'])} in base prices ({m(data['base_cents'])} a book)")
    typer.echo(f"valued    {data['valued']:,} of {data['books']:,} books · {m(data['value_cents'])} estimated, one copy each"
               + (f" · median {m(data['median_cents'])} where the market priced it" if data["median_cents"] else ""))
    typer.echo("basis     " + " · ".join(f"{v['books']:,} {k}" for k, v in sorted(data["by_basis"].items())))
    typer.echo("confidence " + " · ".join(f"{n:,} {k}" for k, n in sorted(data["by_confidence"].items())))
    for s in data["sources"]:
        typer.echo(f"source    {s['name']}: asked about {s['asked']:,}, priced {s['found']:,}, last asked {day(s['last_fetched'])}")
    table([{"id": b["book_id"], "title": b["title"], "value": m(b["value_cents"]), "basis": b["basis"], "confidence": b["confidence"]}
           for b in data["top"]], [("id", "Book"), ("title", "Title"), ("value", "Value"), ("basis", "Basis"), ("confidence", "Confidence")],
          empty="nothing valued from market prices yet")
    typer.echo(f"rarity    {data['rarity']['rare']:,} read rare, {data['rarity']['scarce']:,} scarce (bookstore market rare)")


@app.command("rare")
def rare(limit: Annotated[int, typer.Option(help="How many books to list.", min=1, max=1000)] = 30,
         level: Annotated[Optional[str], typer.Option(help="Only rare, or only scarce.")] = None,
         as_json: JsonOption = False) -> None:
    """The books that read rare or scarce, highest score first, with the signs behind each: worth a closer
    look before pricing (signs, not an appraisal)."""
    if level not in (None, *rarity.LEVELS):
        fail(f"--level is one of: {', '.join(rarity.LEVELS)}")
    currency = current().currency
    books = rarity.rarest(limit=limit, level=level)
    if as_json:
        emit(books)
        return
    m = lambda v: fmt_money(v, currency) if v else ""  # noqa: E731
    table([{"id": b["book_id"], "title": b["title"], "author": ", ".join(b["authors"][:2]), "year": b["published_year"] or "",
            "level": b["level"], "score": b["score"], "value": m(b["value_cents"]) if b["basis"] != "similar" else "",
            "asking": m(b["asking_cents"]), "signs": "; ".join(s["text"] for s in b["signals"])} for b in books],
          [("id", "Book"), ("title", "Title"), ("author", "Author"), ("year", "Year"), ("level", "Level"), ("score", "Score"),
           ("value", "Value"), ("asking", "Asking"), ("signs", "Signs")], empty="nothing reads rare yet (bookstore market value)")
