"""``bookstore add``: catalog one book by ISBN or by title and author."""

from __future__ import annotations

from typing import Optional

import typer
from django_typer.management import Typer

from ....core import isbn as isbnlib
from ....core.records import Observation
from ... import cli
from ... import services as intake

app = Typer(help="Catalog one book by ISBN (looked up) or by title and author.")


@app.command()
@cli.errors
def add(
    isbn: Optional[str] = typer.Argument(None, help="ISBN-10 or ISBN-13. Looked up online unless --offline."),
    title: Optional[str] = typer.Option(None, help="Title, when there is no ISBN (or to override)."),
    author: Optional[list[str]] = typer.Option(None, "--author", "-a", help="Author; repeat for several."),
    receive: int = typer.Option(0, help="Copies to put into stock."),
    price: Optional[str] = typer.Option(None, help="Ticket price, e.g. 3.50."),
    cost: Optional[str] = typer.Option(None, help="What a copy cost the shop."),
    condition: str = typer.Option("good", help="new, fine, very_good, good, fair or poor."),
    location: Optional[str] = typer.Option(None, help="Shelf path, e.g. Fiction/British."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
    as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP),
) -> None:
    """Catalog one book by ISBN (looked up) or by title and author."""
    isbn13 = isbnlib.normalize(isbn) if isbn else None
    if isbn and not isbn13:
        cli.fail(f"not a valid ISBN: {isbn}")
    if not (isbn13 or title):
        cli.fail("give an ISBN or --title")
    if not 0 <= receive <= 500:
        cli.fail("--receive must be between 0 and 500")
    obs = Observation(source="cli", isbn=isbn13, title=title, authors=author or [], receive=receive,
                      price_cents=cli.money(price, "price"), cost_cents=cli.money(cost, "cost"), condition=cli.condition(condition),
                      location=location)
    shop = cli.settings(offline=offline)
    with cli.lookup(shop) as found:
        scan = intake.ingest(shop, found, obs)
    if scan["status"] == "review" and isbn13 and not scan["candidates"] and title:
        scan = intake.accept(scan["id"])
    if as_json:
        cli.emit(scan)
        return
    cli.show_scan(scan)
    if scan["status"] == "review":
        typer.echo(f"  choose: bookstore review accept {scan['id']} --candidate N   (or --title/--author to catalog as typed)")
