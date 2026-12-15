"""``bookstore locations``: the shelf tree."""

from __future__ import annotations

import typer
from django_typer.management import Typer

from ....catalog.cli import JsonOption, emit, errors
from ... import services

app = Typer(help="The shelf tree with in-stock counts.")


@app.command()
@errors
def locations(as_json: JsonOption = False) -> None:
    """The shelf tree with in-stock counts."""
    items = services.locations()
    if as_json:
        emit(items)
        return
    for loc in items:
        typer.echo(f"{'  ' * loc['depth']}{loc['name']}  ({loc['in_stock']})")
    if not items:
        typer.echo("(no locations yet: `bookstore move SKU Fiction/British` creates them)")
