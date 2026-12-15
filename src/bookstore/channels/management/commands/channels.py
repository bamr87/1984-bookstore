"""``bookstore channels``: the sales channels from the command line: how they stand, a sync or reconcile run
now, an inventory file for any marketplace, and a Biblio order entered from Biblio's email."""

from __future__ import annotations

import json
import sys

import typer
from django_typer.management import Typer

from ....conf import SALES_CHANNELS
from ....core.errors import DomainError
from ....core.money import parse as parse_money
from ... import services
from ...http import ProviderError

app = Typer(help="Sales channels: Shopify, eBay, AbeBooks and Biblio.", no_args_is_help=True)


def _channel(channel: str) -> str:
    if channel not in SALES_CHANNELS:
        raise typer.BadParameter(f"channel must be one of: {', '.join(SALES_CHANNELS)}")
    return channel


def _cents(text: str | None, what: str) -> int | None:
    try:
        return parse_money(text) if text not in (None, "") else None
    except ValueError as exc:
        raise typer.BadParameter(f"{what}: {exc}") from exc


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (DomainError, ProviderError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


@app.command("status")
def status(as_json: bool = typer.Option(False, "--json", help="Machine-readable output")) -> None:
    """Each channel: on or off (and what it still needs), its listings by status, its last runs and errors."""
    items = services.status()
    if as_json:
        typer.echo(json.dumps(items, indent=2))
        return
    for c in items:
        state = "on" if c["enabled"] else ("paused" if c["paused"] else f"off: set {', '.join(c['missing'])}")
        counts = ", ".join(f"{k} {v}" for k, v in c["listings"].items() if v) or "no listings"
        typer.echo(f"{c['label']:9} {state}")
        typer.echo(f"          {counts}; orders needing attention: {c['orders_needing_attention']}")
        for kind, run in (c["last_sync"] or {}).items():
            typer.echo(f"          last {kind}: {run['started_at']} {run['counts']}{' ERROR ' + run['error'] if run['error'] else ''}")
        for e in c["errors"][:5]:
            typer.echo(f"          ! {e['sku']} ({e['want']}): {e['error'][:120]}")


@app.command("sync")
def sync(channel: str = typer.Argument(..., help="shopify, ebay, abebooks or biblio"),
         sku: list[str] = typer.Option([], "--sku", help="Only these copies (repeat the option)"),
         purge: bool = typer.Option(False, "--purge", help="Biblio: send a file that replaces the whole inventory there")) -> None:
    """List, update or end every listing on a channel now (or only some copies)."""
    _channel(channel)
    _run(services.require_enabled, channel)
    if sku:
        from ....inventory.models import Copy

        for ref in sku:
            copy = Copy.objects.filter(sku=ref).first()
            if copy is None:
                raise typer.BadParameter(f"no copy {ref}")
            typer.echo(f"{ref}: {_run(services.sync_copy, copy.id, [channel]).get(channel, 'skipped')}")
        return
    result = _run(services.upload_biblio, purge=True) if channel == "biblio" and purge else _run(services.sync_all, channel)
    typer.echo(json.dumps(result))


@app.command("reconcile")
def reconcile(channel: str = typer.Argument("", help="One channel; every channel that is on when left out")) -> None:
    """Fix drift both ways: list what is missing, end what has gone, and end listings a channel still shows
    for copies that have left the shop (the worker does this every 15 minutes)."""
    from ....conf import current

    names = [_channel(channel)] if channel else list(current().enabled_channels)
    if not names:
        typer.echo("no channel is on; see `bookstore channels status`")
        return
    for name in names:
        typer.echo(f"{name}: {json.dumps(_run(services.reconcile, name))}")


@app.command("feed")
def feed(kind: str = typer.Argument(..., help="uiee or tsv")) -> None:
    """Every copy that may be listed, as a UIEE or tab-delimited file on stdout, for any marketplace that
    takes one (redirect it to a file)."""
    if kind not in ("uiee", "tsv"):
        raise typer.BadParameter("a feed is uiee or tsv")
    sys.stdout.write(_run(services.feed, kind))


@app.command("poll")
def poll(channel: str = typer.Argument(..., help="ebay or abebooks")) -> None:
    """Bring in a channel's new orders now (the worker does this every 5 minutes)."""
    if channel not in ("ebay", "abebooks"):
        raise typer.BadParameter("orders are polled from ebay and abebooks; Shopify sends them, Biblio emails them")
    typer.echo(json.dumps(_run(services.poll_orders, channel)))


@app.command("import-order")
def import_order(channel: str = typer.Argument(..., help="biblio (its orders come by email)"),
                 order_id: str = typer.Option(..., "--order-id", help="Biblio's order number"),
                 sku: list[str] = typer.Option(..., "--sku", help="A SKU, or SKU=PRICE when it sold for other than its ticket (repeat)"),
                 shipping: str = typer.Option("", help="Shipping charged, e.g. 4.00"),
                 tax: str = typer.Option("", help="Tax charged"),
                 paid: str = typer.Option("", help="What Biblio took (default: the order's total)"),
                 email: str = typer.Option("", help="The buyer's email"),
                 name: str = typer.Option("", help="The buyer's name"),
                 phone: str = typer.Option("", help="The buyer's phone"),
                 line1: str = typer.Option("", help="Address line 1"),
                 line2: str = typer.Option("", help="Address line 2"),
                 city: str = typer.Option(""), region: str = typer.Option(""),
                 postal_code: str = typer.Option("", "--postal-code"), country: str = typer.Option("")) -> None:
    """Enter a Biblio order read from Biblio's email. Entering the same order number again changes nothing."""
    if channel != "biblio":
        raise typer.BadParameter("only Biblio's orders are entered by hand: Shopify sends its own, eBay and AbeBooks are polled")
    lines = []
    for entry in sku:
        ref, _, price = entry.partition("=")
        lines.append((ref.strip(), _cents(price, f"price of {ref}") if price else None))
    address = {"name": name, "line1": line1, "line2": line2, "city": city, "region": region, "postal_code": postal_code, "country": country}
    order, made = _run(services.enter_biblio_order, order_id=order_id, lines=lines, shipping_cents=_cents(shipping, "shipping") or 0,
                       tax_cents=_cents(tax, "tax") or 0, paid_cents=_cents(paid, "paid"), email=email or None, name=name, phone=phone,
                       address=address if any(address.values()) else None)
    typer.echo(f"{order.number}: {'entered' if made else 'already entered'}, {order.status}, total {order.total_cents / 100:.2f}")
    if order.needs_attention:
        typer.echo(f"needs attention: {order.attention_reason}")
