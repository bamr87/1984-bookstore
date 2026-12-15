"""``bookstore mirror``: the local Open Library, built from its data dumps, and lookups in it."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

import typer
from django_typer.management import Typer

from ....core import isbn as isbnlib
from ....intake import cli

app = Typer(help="A local Open Library built from its data dumps: build it, look things up in it.", no_args_is_help=True)
# The mirror is a file of its own: nothing here touches the shop's database, so these commands skip Django's
# system checks (one asks Postgres its version), and a mirror builds on a machine that cannot reach the shop.
sys.modules[__name__].Command.requires_system_checks = []
WHY = "no mirror: set BOOKSTORE_OPENLIBRARY_MIRROR to a file built by bookstore mirror build"


@app.command("build")
def build(
    dumps: Path = typer.Argument(..., help="Folder with ol_dump_{authors,works,editions}_*.txt.gz (tools/openlibrary/fetch_dumps.sh)."),
    out: Path = typer.Option(Path("openlibrary.sqlite"), help="The mirror file to write."),
    jobs: int = typer.Option(8, min=1, max=256, help="Processes parsing the dumps."),
) -> None:
    """Build the local Open Library from its data dumps (tens of millions of records: allow an hour or two)."""
    from ...mirror import build as build_mirror

    if not dumps.is_dir():
        cli.fail(f"no folder {dumps}")
    try:
        meta = build_mirror(dumps, out, jobs=jobs, progress=typer.echo)
    except (FileNotFoundError, OSError) as exc:
        cli.fail(str(exc))
    typer.echo(f"set BOOKSTORE_OPENLIBRARY_MIRROR={out.resolve()}  (dump {meta['dump']}: {int(meta['works']):,} works, "
               f"{int(meta['editions']):,} editions, {int(meta['isbns']):,} ISBNs)")


@app.command("info")
def info(as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP)) -> None:
    """What the mirror holds and which dump it was built from."""
    mirror = cli.mirror_or_fail(cli.settings(), WHY)
    try:
        if as_json:
            cli.emit({"path": str(mirror.path), **mirror.meta})
            return
        for key, value in mirror.meta.items():
            typer.echo(f"  {key:<10}{int(value):,}" if value.isdigit() and key != "schema" else f"  {key:<10}{value}")
    finally:
        mirror.close()


@app.command("search")
def search(
    title: str = typer.Argument(..., help="Title words (or any words)."),
    author: Optional[str] = typer.Option(None, help="Author, e.g. 'Austen, Jane'."),
    limit: int = typer.Option(10, min=1, max=200, help="At most this many works."),
    as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP),
) -> None:
    """Works in the mirror by title and author."""
    mirror = cli.mirror_or_fail(cli.settings(), WHY)
    try:
        rows = mirror.search_works(title, author, limit=limit) or mirror.general(f"{title} {author or ''}", limit=limit)
        found = [{"work": f"OL{r['id']}W", "title": r["title"] + (f": {r['subtitle']}" if r["subtitle"] else ""), "authors": r["authors"],
                  "year": r["first_publish_year"], "editions": r["edition_count"]} for r in rows]
    finally:
        mirror.close()
    if as_json:
        cli.emit(found)
        return
    cli.table(found, [("work", "WORK"), ("title", "TITLE"), ("authors", "AUTHORS"), ("year", "FIRST"), ("editions", "EDITIONS")])


@app.command("isbn")
def isbn(isbn: str = typer.Argument(..., help="ISBN-10 or ISBN-13."), as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP)) -> None:
    """The edition behind an ISBN."""
    isbn13 = isbnlib.normalize(isbn)
    if not isbn13:
        cli.fail(f"not a valid ISBN: {isbn}")
    mirror = cli.mirror_or_fail(cli.settings(), WHY)
    try:
        edition = mirror.edition_by_isbn(isbn13)
    finally:
        mirror.close()
    if edition is None:
        cli.fail(f"the mirror has no edition with ISBN {isbn13}")
    if as_json:
        cli.emit(edition.__dict__)
        return
    for key, value in edition.__dict__.items():
        if value:
            typer.echo(f"  {key:<16}{', '.join(value) if isinstance(value, list) else value}")
