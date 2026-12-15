"""``bookstore edit``: correct a catalog entry."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ... import services
from ...cli import errors, fail

app = Typer(help="Correct a catalog entry.")


@app.command()
@errors
def edit(
    book_id: int,
    title: Annotated[str | None, typer.Option()] = None,
    author: Annotated[list[str] | None, typer.Option("--author", "-a", help="Replaces the authors; repeat for several.")] = None,
    isbn: Annotated[str | None, typer.Option()] = None,
    publisher: Annotated[str | None, typer.Option()] = None,
    year: Annotated[int | None, typer.Option()] = None,
    binding: Annotated[str | None, typer.Option()] = None,
    subject: Annotated[list[str] | None, typer.Option("--subject", help="Replaces the subjects; repeat for several.")] = None,
    verified: Annotated[bool | None, typer.Option("--verified/--unverified")] = None,
) -> None:
    """Correct a catalog entry."""
    fields = {k: v for k, v in {"title": title, "authors": author, "isbn13": isbn, "publisher": publisher, "published_year": year,
                                "binding": binding, "subjects": subject, "verified": verified}.items() if v is not None}
    if not fields:
        fail("nothing to change")
    book = services.update_book(book_id, **fields)
    typer.echo(f"book {book_id} updated: {book['title']}")
