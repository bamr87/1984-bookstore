"""``bookstore collection``: hand-picked groups of books."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ... import organize
from ...cli import errors, table

app = Typer(help="Hand-picked groups of books (a display table, a catalogue, a want list).", no_args_is_help=True)


@app.command("create")
@errors
def create(name: str, description: Annotated[str | None, typer.Option()] = None) -> None:
    """Make a collection (or give one a new description)."""
    organize.create_collection(name, description)
    typer.echo(f"collection {name!r} ready")


@app.command("add")
@errors
def add(name: str, book_ids: list[int]) -> None:
    """Put books in a collection."""
    coll = organize.add_to_collection(name, *book_ids)
    typer.echo(f"{coll['name']}: {len(coll['books'])} book(s)")


@app.command("remove")
@errors
def remove(name: str, book_ids: list[int]) -> None:
    """Take books out of a collection."""
    coll = organize.remove_from_collection(name, *book_ids)
    typer.echo(f"{coll['name']}: {len(coll['books'])} book(s)")


@app.command("show")
@errors
def show(name: Annotated[str | None, typer.Argument()] = None) -> None:
    """Every collection, or the books in one."""
    if name is None:
        table(organize.collections(), [("name", "COLLECTION"), ("books", "BOOKS"), ("description", "DESCRIPTION")], empty="no collections")
        return
    coll = organize.collection(name)
    typer.secho(coll["name"], bold=True)
    table(coll["books"], [("id", "ID"), ("title", "TITLE")], empty="  (empty)")
