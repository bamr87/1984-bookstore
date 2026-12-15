"""``bookstore price``: reprice a copy."""

from __future__ import annotations

import typer
from django_typer.management import Typer

from ....catalog.cli import errors, money, show_money
from ... import services

app = Typer(help="Reprice a copy.")


@app.command()
@errors
def price(sku: str, amount: str) -> None:
    """Reprice a copy."""
    copy = services.set_price(sku, money(amount, "price"))
    typer.echo(f"{copy['sku']} now {show_money(copy['price_cents'])}")
