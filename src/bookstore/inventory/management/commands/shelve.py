"""``bookstore shelve``: a section for each unshelved copy, from its subjects."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....catalog import organize
from ....catalog.cli import errors, table

app = Typer(help="Suggest (or apply) a section for each unshelved copy from its subjects.")


@app.command()
@errors
def shelve(
    apply: Annotated[bool, typer.Option("--apply", help="Move the copies (default: only show the plan).")] = False,
    root: Annotated[str, typer.Option(help="Put sections under this path, e.g. Main Floor.")] = "",
    all_copies: Annotated[bool, typer.Option("--all", help="Re-shelve shelved copies too.")] = False,
) -> None:
    """Suggest (or apply) a section for each unshelved copy from its subjects."""
    plan = organize.shelving_plan(root=root, only_unshelved=not all_copies)
    table(plan, [("sku", "SKU"), ("title", "TITLE"), ("from", "FROM"), ("to", "TO")], empty="nothing to shelve")
    if apply and plan:
        typer.echo(f"moved {organize.apply_plan(plan)} copies")
    elif plan:
        typer.echo("\nrun again with --apply to move them")
