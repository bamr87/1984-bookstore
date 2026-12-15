"""``bookstore withdraw``: take a copy out of stock for good."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog.cli import errors
from ... import services

app = Typer(help="Take a copy out of stock for good.")


@app.command()
@errors
def withdraw(sku: str, reason: Annotated[str, typer.Option(help="damaged, lost, donated …")]) -> None:
    """Take a copy out of stock for good."""
    copy = services.withdraw(sku, reason)
    typer.echo(f"{copy['sku']} withdrawn: {reason}")
