"""``bookstore receive``: put copies of a catalogued book into stock."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog.cli import errors, money
from ... import services

app = Typer(help="Put copies of a catalogued book into stock.")


@app.command()
@errors
def receive(
    book_id: int,
    quantity: Annotated[int, typer.Option("--qty", "-n", help="How many copies.")] = 1,
    price: Annotated[str | None, typer.Option(help="Ticket price, e.g. 3.50.")] = None,
    cost: Annotated[str | None, typer.Option(help="What a copy cost the shop.")] = None,
    condition: Annotated[str, typer.Option(help="new, fine, very_good, good, fair or poor.")] = "good",
    location: Annotated[str | None, typer.Option(help="Shelf path, e.g. Fiction/British.")] = None,
    notes: Annotated[str | None, typer.Option(help="The shop's own notes (never shown to a buyer).")] = None,
) -> None:
    """Put copies of a catalogued book into stock."""
    copies = services.receive(book_id, quantity=quantity, condition=condition, price_cents=money(price, "price"),
                              cost_cents=money(cost, "cost"), location=location, notes=notes)
    typer.echo("received " + ", ".join(cp["sku"] for cp in copies))
