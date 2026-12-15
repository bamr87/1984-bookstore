"""``bookstore embed``: embeddings of the catalog's books and of the pages scanned inside them."""

from __future__ import annotations

from typing import Annotated, Optional

import typer
from django_typer.management import Typer

from ....conf import current
from ... import ai
from ...cli import fail

app = Typer(help="Embed the catalog's books, and the pages scanned inside them, with the local Ollama (BOOKSTORE_OLLAMA_URL).")


@app.command()
def embed(
    force: Annotated[bool, typer.Option("--force", help="Embed every book again, not only the changed ones.")] = False,
    limit: Annotated[Optional[int], typer.Option(help="Stop after this many books (and this many pages).", min=1)] = None,
    pages: Annotated[bool, typer.Option("--pages/--no-pages", help="Also embed the pages scanned inside books.")] = True,
) -> None:
    """Embed the catalog's books, and the pages scanned inside them, with the local Ollama
    (BOOKSTORE_OLLAMA_URL), for search by meaning and Ask."""

    def progress(done: int, total: int) -> None:
        if done % 256 == 0 or done == total:
            typer.echo(f"  {done}/{total}")

    try:
        ollama = ai.ollama(current())
        tally = ai.embed_catalog(ollama, force=force, limit=limit, progress=progress)
        typer.echo(f"embedded {tally['embedded']} book(s) with {ollama.embed_model}; {tally['books']} in the catalog")
        if pages:
            done = ai.embed_pages(ollama, force=force, limit=limit, progress=progress)
            typer.echo(f"embedded {done['embedded']} page(s) from inside books; {done['pages']} pages scanned")
    except ai.AIUnavailable as exc:
        fail(str(exc))
