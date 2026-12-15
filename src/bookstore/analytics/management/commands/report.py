"""``bookstore report``: analysis of the stock, the sales and the catalog."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog.cli import JsonOption, emit, errors, fail, show_money, table
from ... import services

app = Typer(help="Analysis of the stock, the sales and the catalog.", no_args_is_help=True)


@app.command("summary")
@errors
def summary(as_json: JsonOption = False) -> None:
    """Stock, value, sales, intake and catalog quality at a glance."""
    s = services.summary()
    if as_json:
        emit(s)
        return
    m = show_money
    cp, sv, sa, sc, q = s["copies"], s["stock_value"], s["sales"], s["scans"], s["quality"]
    typer.echo(f"catalog   {s['books']} books by {s['authors']} authors")
    typer.echo(f"stock     {cp['in_stock']} in stock · {cp['reserved']} reserved · {cp['sold']} sold · {cp['withdrawn']} withdrawn")
    typer.echo(f"value     {m(sv['retail_cents'])} retail · {m(sv['cost_cents'])} cost · {sv['unpriced_copies']} unpriced"
               + (f" · avg {s['average_days_in_stock']} days on the shelf" if s["average_days_in_stock"] is not None else ""))
    typer.echo(f"sales     {sa['units']} units · {m(sa['revenue_cents'])} revenue · {m(sa['margin_cents'])} margin on {sa['units_with_cost']} costed")
    typer.echo(f"intake    {sc['pending']} pending · {sc['review']} in review · {sc['accepted']} accepted · {sc['rejected']} rejected")
    mk = s["market"]
    typer.echo(f"market    {mk['books_valued']} books valued, {mk['priced_by_market']} from market prices · {m(mk['value_cents'])} estimated "
               f"+ {m(mk['base_cents'])} base each = {m(mk['total_cents'])} total (one copy each) · {m(mk['in_stock_total_cents'])} "
               f"for the copies in stock")
    typer.echo("quality   " + " · ".join(f"{v} {k.replace('_', ' ')}" for k, v in q.items()))


@app.command("by")
@errors
def by(
    dimension: Annotated[str, typer.Argument(help=", ".join(services.BREAKDOWNS))],
    limit: Annotated[int, typer.Option(help="At most this many groups.")] = 25,
    as_json: JsonOption = False,
) -> None:
    """Titles, stock, value and sales grouped by subject, author, location …"""
    if dimension not in services.BREAKDOWNS:
        fail(f"breakdown by one of: {', '.join(services.BREAKDOWNS)}")
    rows = services.breakdown(dimension, limit=limit)
    if as_json:
        emit(rows)
        return
    table([{**r, "value": show_money(r["retail_cents"]), "market": show_money(r["value_cents"]), "total": show_money(r["total_cents"])}
           for r in rows],
          [("key", dimension.upper()), ("titles", "TITLES"), ("in_stock", "IN STOCK"), ("value", "VALUE"), ("sold", "SOLD"),
           ("market", "MARKET VALUE"), ("total", "TOTAL")])


@app.command("sales")
@errors
def sales(period: Annotated[str, typer.Option(help="day, week (ISO), month or year.")] = "month", as_json: JsonOption = False) -> None:
    """Units, revenue and margin per period."""
    rows = services.sales_by_period(period=period)
    if as_json:
        emit(rows)
        return
    table([{**r, "revenue": show_money(r["revenue_cents"]), "margin": show_money(r["margin_cents"])} for r in rows],
          [("period", period.upper()), ("units", "UNITS"), ("revenue", "REVENUE"), ("margin", "MARGIN")], empty="no sales yet")


@app.command("aging")
@errors
def aging(
    slow: Annotated[int | None, typer.Option(help="List copies older than this many days.")] = None,
    as_json: JsonOption = False,
) -> None:
    """How long stock has been on the shelf (and, with --slow, which copies)."""
    rows = services.slow_movers(days=slow) if slow else services.aging()
    if as_json:
        emit(rows)
        return
    if slow:
        table(rows, [("sku", "SKU"), ("title", "TITLE"), ("days", "DAYS"), ("location", "LOCATION")], empty="nothing that old")
    else:
        table([{**r, "value": show_money(r["retail_cents"])} for r in rows], [("bucket", "AGE"), ("copies", "COPIES"), ("value", "VALUE")])
