"""``bookstore history``: the audit trail."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog.cli import JsonOption, emit, errors, table
from ... import services

app = Typer(help="The audit trail: every receipt, move, price change, sale and edit.")


@app.command()
@errors
def history(
    book: Annotated[int | None, typer.Option(help="One book's events.")] = None,
    sku: Annotated[str | None, typer.Option(help="One copy's events.")] = None,
    limit: Annotated[int, typer.Option(help="The latest this many.")] = 50,
    as_json: JsonOption = False,
) -> None:
    """The audit trail: every receipt, move, price change, sale and edit."""
    events = services.history(book_id=book, copy=sku, limit=limit)
    if as_json:
        emit(events)
        return
    table([{**e, "detail": ", ".join(f"{k}={v}" for k, v in e["detail"].items())} for e in events],
          [("at", "WHEN"), ("kind", "EVENT"), ("book_id", "BOOK"), ("detail", "DETAIL")])
