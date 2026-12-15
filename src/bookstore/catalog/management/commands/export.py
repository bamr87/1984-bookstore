"""``bookstore export``: the catalog or the copies as CSV."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
from django_typer.management import Typer

from ....inventory.services import STATUSES
from ... import exports
from ...cli import errors, fail

app = Typer(help="Export the catalog or the copies as CSV.")


@app.command()
@errors
def export(
    kind: Annotated[str, typer.Argument(help="books or copies")],
    out: Annotated[Path | None, typer.Option("--out", "-o", help="File to write (default: standard output).")] = None,
    status: Annotated[str | None, typer.Option(help="copies only: one status.")] = None,
) -> None:
    """Export the catalog or the copies as CSV."""
    if kind not in ("books", "copies"):
        fail("export books or copies")
    if status and status not in STATUSES:
        fail(f"status must be one of: {', '.join(STATUSES)}")
    handle = open(out, "w", newline="", encoding="utf-8") if out else sys.stdout  # standard output stays open
    try:
        count = exports.export_books(handle) if kind == "books" else exports.export_copies(handle, status=status)
    finally:
        if out:
            handle.close()
    if out:
        typer.echo(f"wrote {count} {kind} to {out}")
