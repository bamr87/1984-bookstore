"""``bookstore reindex``: rebuild every book's search vector."""

from __future__ import annotations

import typer
from django_typer.management import Typer

from ... import services
from ...cli import errors

app = Typer(help="Rebuild the full-text search index.")


@app.command()
@errors
def reindex() -> None:
    """Rebuild the full-text search index."""
    typer.echo(f"indexed {services.reindex_all()} books")
