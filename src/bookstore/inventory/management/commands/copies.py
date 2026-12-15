"""``bookstore copies``: list copies."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog.cli import JsonOption, emit, errors, show_money, table
from ... import services

app = Typer(help="List copies.")


@app.command()
@errors
def copies(
    status: Annotated[str | None, typer.Option(help="in_stock, reserved, sold or withdrawn.")] = None,
    location: Annotated[str | None, typer.Option(help="A shelf: its copies and those below it.")] = None,
    book: Annotated[int | None, typer.Option(help="One book's copies.")] = None,
    limit: Annotated[int, typer.Option(help="At most this many.")] = 100,
    as_json: JsonOption = False,
) -> None:
    """List copies."""
    items = services.list_copies(book_id=book, status=status, location=location, limit=limit)
    if as_json:
        emit(items)
        return
    table([{**i, "price": show_money(i["price_cents"])} for i in items],
          [("sku", "SKU"), ("title", "TITLE"), ("status", "STATUS"), ("condition", "CONDITION"), ("price", "PRICE"), ("location", "LOCATION")])
