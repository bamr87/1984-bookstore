"""``bookstore sell``: record a sale at the till (an order of one line)."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog.cli import errors, money, show_money
from ....sales.models import Channel, OrderLine
from ... import services

app = Typer(help="Record a sale.")


@app.command()
@errors
def sell(
    sku: str,
    price: Annotated[str | None, typer.Option(help="Sale price (default: the ticket price).")] = None,
    channel: Annotated[str, typer.Option(help=f"Where it sold: {', '.join(Channel.values)}.")] = Channel.STORE.value,
) -> None:
    """Record a sale."""
    copy = services.sell(sku, price_cents=money(price, "price"), channel=channel)
    line = OrderLine.objects.filter(copy_id=copy["id"], active=True).order_by("-id").first()
    typer.echo(f"sold {copy['sku']} ({copy['title']}) for {show_money(line.price_cents if line else None)}")
