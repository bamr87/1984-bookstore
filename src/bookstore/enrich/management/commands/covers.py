"""``bookstore covers``: front covers as local files."""

from __future__ import annotations

from pathlib import Path

import typer
from django_typer.management import Typer

from ....intake import cli

app = Typer(help="Front covers as local files.", no_args_is_help=True)


@app.callback()
def covers() -> None:
    """Front covers as local files. (A group, so its one command keeps its name: ``bookstore covers fetch``.)"""


@app.command("fetch")
@cli.errors
def fetch(
    folder: Path = typer.Argument(..., help="Where the covers go ({cover id}-{size}.jpg); point BOOKSTORE_COVERS at it."),
    sizes: str = typer.Option("M,L", help="Open Library sizes: S, M, L."),
    workers: int = typer.Option(4, min=1, max=16, help="Downloads at a time."),
) -> None:
    """Download the front cover of every catalogued book (and of the editions its card points to)."""
    from ...covers import fetch as fetch_covers

    shop = cli.settings()
    if shop.offline:
        cli.fail("covers come from Open Library: not while offline (BOOKSTORE_OFFLINE)")
    try:
        tally = fetch_covers(folder, sizes=tuple(x.strip().upper() for x in sizes.split(",") if x.strip()), workers=workers,
                             user_agent=shop.user_agent, progress=lambda n, total: typer.echo(f"  {n}/{total}"))
    except ValueError as exc:
        cli.fail(str(exc))
    typer.echo(f"{tally['covers']} cover(s) for the catalog: {tally['downloaded']} downloaded, {tally['missing']} missing at Open Library, "
               f"{tally['failed']} failed; set BOOKSTORE_COVERS={folder.resolve()}")
