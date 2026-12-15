"""``bookstore dupes``: find probable duplicate books, and merge them."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ... import services
from ...cli import errors

app = Typer(help="Find probable duplicate books, and merge them.")


@app.command()
@errors
def dupes(merge: Annotated[tuple[int, int] | None, typer.Option(help="KEEP DROP: fold the second book into the first.")] = None) -> None:
    """Find probable duplicate books, and merge them."""
    if merge:
        book = services.merge_books(merge[0], merge[1])
        typer.echo(f"merged {merge[1]} into {merge[0]}: {book['title']}")
        return
    groups = services.duplicates()
    for group in groups:
        typer.echo(" = ".join(f"[{b['id']}] {b['title']} ({', '.join(b['authors'])}; {b['isbn13'] or 'no isbn'}; {b['stock']['in_stock']} in stock)"
                              for b in group))
    typer.echo(f"{len(groups)} group(s)" + (" — merge with: bookstore dupes --merge KEEP DROP" if groups else ""))
