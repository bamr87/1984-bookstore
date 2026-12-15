"""``bookstore show``: everything about one book."""

from __future__ import annotations

import typer
from django_typer.management import Typer

from ....enrich.editions import editions_of
from ....inventory import services as inventory
from ....scan.cards import cards_of_book
from ... import services
from ...cli import JsonOption, emit, errors, fail, show_money, table

app = Typer(help="Everything about one book: details, copies, cards, editions.")


@app.command()
@errors
def show(book_id: int, as_json: JsonOption = False) -> None:
    """Everything about one book: details, copies, history."""
    book = services.get_book(book_id)
    if book is None:
        fail(f"no book {book_id}")
    book["copies"] = inventory.list_copies(book_id=book_id, limit=500)
    book["editions"] = editions_of(book_id)
    book["cards"] = cards_of_book(book_id)
    if as_json:
        emit(book)
        return
    typer.secho(book["title"] + (f": {book['subtitle']}" if book["subtitle"] else ""), bold=True)
    for label, value in (
        ("by", ", ".join(book["authors"])), ("isbn", book["isbn13"]),
        ("published", " ".join(str(x) for x in (book["publisher"], book["published_year"]) if x)),
        ("binding", book["binding"]), ("pages", book["pages"]), ("subjects", "; ".join(book["subjects"][:8])), ("tags", ", ".join(book["tags"])),
        ("collections", ", ".join(book["collections"])), ("source", f"{book['source']}{' (verified)' if book['verified'] else ' (unverified)'}"),
    ):
        if value:
            typer.echo(f"  {label:<12}{value}")
    table([{**cp, "price": show_money(cp["price_cents"])} for cp in book["copies"]],
          [("sku", "SKU"), ("status", "STATUS"), ("condition", "CONDITION"), ("price", "PRICE"), ("location", "LOCATION")], empty="  no copies")
    for card in book["cards"]:
        f = card["card"]
        typer.echo(f"  card p.{card['page']}: " + " · ".join(str(x) for x in (f.get("publisher"), f.get("list_price"), f.get("binding"), f.get("section")) if x)
                   + "".join(f"\n    received {r['date']} × {r.get('quantity_as_written') or '?'}" for r in f.get("received") or []))
    _inside(book_id)
    if book["editions"]:
        typer.echo("  editions (from the card's evidence):")
        for e in book["editions"]:
            mark = "confirmed" if e["confirmed"] else "probable" if e["probable"] else "possible"
            typer.echo(f"    {e['score']:.2f} {mark:<9} {e['isbn13'] or '(no ISBN)'}  {e['publisher'] or ''} {e['published_year'] or ''} "
                       f"{e['physical_format'] or ''}  [{e.get('edition_id') or e.get('edition_key')}]")


def _inside(book_id: int) -> None:
    """The pages scanned from inside the book, when the library app keeps them."""
    from ....library import services as library

    contents = getattr(library, "contents", None)
    if contents is None:
        return
    front_matter = getattr(library, "FRONT_MATTER", "Front matter")
    for doc in contents(book_id)["documents"]:
        named = [ch for ch in doc["chapters"] if ch["title"] != front_matter]
        isbns = doc["facts"].get("isbns")
        typer.echo(f"  inside: {doc['pages']} page(s) from ocrmd {doc['document']!r}, {len(named)} chapter(s)"
                   + (f"; ISBN printed {', '.join(e['isbn13'] for e in isbns)}" if isbns else "")
                   + f"  (bookstore text show {book_id})")
