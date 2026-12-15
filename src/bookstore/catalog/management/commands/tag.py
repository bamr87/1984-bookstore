"""``bookstore tag``: tag a book, or take tags off."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ... import organize
from ...cli import errors, fail
from ...models import Book

app = Typer(help="Tag a book (signed, first-edition, staff-pick …).")


@app.command()
@errors
def tag(book_id: int, tags: list[str], remove: Annotated[bool, typer.Option("--remove", help="Remove these tags instead.")] = False) -> None:
    """Tag a book (signed, first-edition, staff-pick …)."""
    if not Book.objects.filter(id=book_id).exists():
        fail(f"no book {book_id}")
    result = organize.untag(book_id, *tags) if remove else organize.tag(book_id, *tags)
    typer.echo(f"book {book_id}: {', '.join(result) or '(no tags)'}")
