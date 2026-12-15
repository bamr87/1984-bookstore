"""``bookstore return``: take a sold copy back into stock (its price is refunded on its order)."""

from __future__ import annotations

import typer
from django_typer.management import Typer

from ....catalog.cli import errors
from ... import services

app = Typer(help="Take a sold copy back into stock.")


@app.command()
@errors
def return_copy(sku: str) -> None:
    """Take a sold copy back into stock."""
    copy = services.return_sale(sku)
    typer.echo(f"{copy['sku']} is back in stock")
