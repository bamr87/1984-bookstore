"""``bookstore move``: shelve a copy somewhere."""

from __future__ import annotations

import typer
from django_typer.management import Typer

from ....catalog.cli import errors
from ... import services

app = Typer(help="Shelve a copy somewhere (a path such as Fiction/British/A-F).")


@app.command()
@errors
def move(sku: str, location: str) -> None:
    """Shelve a copy somewhere (a path such as Fiction/British/A-F)."""
    copy = services.move(sku, location)
    typer.echo(f"{copy['sku']} -> {copy['location']}")
