"""``bookstore orders``: orders from every channel, from the command line."""

from __future__ import annotations

import json

import typer
from django_typer.management import Typer

from ... import services

app = Typer(help="Orders from every channel: list them, show one, release expired holds.", no_args_is_help=True)


def _money(cents: int | None) -> str:
    return "" if cents is None else f"{cents / 100:,.2f}"


@app.command("list")
def list_orders(status: str = typer.Option("", help="open, placed, fulfilled or cancelled"),
                channel: str = typer.Option("", help="store, web, shopify, ebay, abebooks, biblio or other"),
                attention: bool = typer.Option(False, "--attention", help="Only orders flagged for a person"),
                limit: int = typer.Option(50, min=1, max=1000),
                as_json: bool = typer.Option(False, "--json", help="Machine-readable output")) -> None:
    """The latest orders, newest first."""
    items = services.list_orders(status=status or None, channel=channel or None, needs_attention=True if attention else None, limit=limit)
    if as_json:
        typer.echo(json.dumps(items, indent=2))
        return
    for o in items:
        flag = " !" if o["needs_attention"] else ""
        typer.echo(f"{o['number']:12} {o['channel']:9} {o['status']:10} {o['payment_status']:18} {_money(o['total_cents']):>10}  {o['placed_at'] or o['created_at']}{flag}")


@app.command("show")
def show(order: str = typer.Argument(..., help="An order number (S-000123) or id"),
         as_json: bool = typer.Option(False, "--json")) -> None:
    """One order with its lines, payments, refunds and shipments."""
    data = services.order_dict(services.get_order(order))
    if as_json:
        typer.echo(json.dumps(data, indent=2))
        return
    typer.echo(f"{data['number']}  {data['channel']}  {data['status']}  {data['payment_status']}")
    for line in data["lines"]:
        state = "" if line["active"] else (" (returned)" if line["returned_at"] else " (off)")
        typer.echo(f"  {line['sku']:12} {line['title'][:50]:50} {_money(line['price_cents']):>10}{state}")
    typer.echo(f"  subtotal {_money(data['subtotal_cents'])}  discount {_money(data['discount_cents'])}  shipping {_money(data['shipping_cents'])}"
               f"  tax {_money(data['tax_cents'])}  total {_money(data['total_cents'])}  paid {_money(data['paid_cents'])}")
    for p in data["payments"]:
        typer.echo(f"  paid {_money(p['amount_cents'])} by {p['method']}{' ref ' + p['reference'] if p['reference'] else ''}")
    for r in data["refunds"]:
        typer.echo(f"  refunded {_money(r['amount_cents'])} by {r['method']}: {r['reason']}")
    if data["needs_attention"]:
        typer.echo(f"  needs attention: {data['attention_reason']}")


@app.command("release-holds")
def release_holds() -> None:
    """Put back the copies of open orders whose hold has run out (the worker does this every minute)."""
    result = services.release_expired_holds()
    typer.echo(f"released {result['released']}, flagged {result['flagged']}")
