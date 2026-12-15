"""``bookstore scan``: barcode photos, or ISBNs a barcode scanner types."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

import typer
from django_typer.management import Typer

from ....core import isbn as isbnlib
from ....core.records import Observation
from ... import cli
from ... import services as intake

app = Typer(help="Scan books: barcode photos, or a USB/Bluetooth scanner (it types the ISBN and Enter).")


@app.command()
@cli.errors
def scan(
    images: Optional[list[Path]] = typer.Argument(None, help="Photos of barcodes. Without any, read ISBNs typed or sent by a barcode scanner."),
    receive: int = typer.Option(0, help="Copies to put into stock per scan (0 = catalog only)."),
    price: Optional[str] = typer.Option(None, help="Ticket price for received copies."),
    condition: str = typer.Option("good", help="Condition of received copies."),
    location: Optional[str] = typer.Option(None, help="Shelf for received copies."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
) -> None:
    """Scan books: barcode photos, or a USB/Bluetooth scanner (it types the ISBN and Enter)."""
    if not 0 <= receive <= 500:
        cli.fail("--receive must be between 0 and 500")
    price_cents = cli.money(price, "price")
    condition = cli.condition(condition)
    shop = cli.settings(offline=offline)
    with cli.lookup(shop) as found:

        def handle(code: str, source: str) -> None:
            isbn13 = isbnlib.from_barcode(code)
            if not isbn13:
                typer.secho(f"  {code!r} is not an ISBN (check digit or length is wrong)", fg=typer.colors.RED)
                return
            obs = Observation(source=source, isbn=isbn13, receive=receive, price_cents=price_cents, condition=condition, location=location)
            cli.show_scan(intake.ingest(shop, found, obs))

        if images:
            from ....scan.barcode import ScanDependencyError, read_isbns

            for image in images:
                try:
                    codes = read_isbns(image)
                except ScanDependencyError as exc:
                    cli.fail(str(exc))
                except (OSError, ValueError) as exc:
                    typer.secho(f"{image}: {exc}", fg=typer.colors.RED)
                    continue
                typer.echo(f"{image}: {len(codes)} ISBN barcode(s)")
                for code in codes:
                    handle(code, "image")
            return
        if sys.stdin.isatty() and not cli.interactive():
            cli.fail("no one to scan for here: give barcode photos, or send ISBNs on standard input")
        person = cli.interactive()
        if person:
            typer.echo("Scan or type ISBNs; an empty line ends.")
        for line in sys.stdin:
            code = line.strip()
            if not code:
                if person:
                    break
                continue
            handle(code, "wedge")
