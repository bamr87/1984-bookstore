"""``bookstore process``: match the pending scans."""

from __future__ import annotations

from typing import Optional

import typer
from django_typer.management import Typer

from ... import cli

app = Typer(help="Match pending scans against Open Library (and Google Books, with a key).")


@app.command()
@cli.errors
def process(
    limit: Optional[int] = typer.Option(None, help="Stop after this many scans."),
    again: bool = typer.Option(False, "--again", help="Also re-match scans already waiting in review."),
    refresh: bool = typer.Option(False, "--refresh", help="Ask the providers again instead of using cached answers."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
) -> None:
    """Match pending scans against Open Library (and Google Books, with a key)."""
    shop = cli.settings(offline=offline)
    with cli.lookup(shop) as found:
        if refresh:
            with found.refreshing():
                cli.run_matching(shop, found, limit=limit, include_review=again)
        else:
            cli.run_matching(shop, found, limit=limit, include_review=again)
