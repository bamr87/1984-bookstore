"""``bookstore ask``: a question answered from the catalog by the local chat model."""

from __future__ import annotations

from typing import Annotated

import typer
from django_typer.management import Typer

from ....conf import current
from ... import ai
from ...cli import emit, fail

app = Typer(help="Ask the catalog a question; the local chat model answers from the books it finds, citing them.")


@app.command()
def ask(question: Annotated[list[str], typer.Argument(help="The question, in words.")],
        as_json: Annotated[bool, typer.Option("--json", help="Print JSON instead of text.")] = False) -> None:
    """Ask the catalog a question; the local chat model answers from the books it finds, citing them."""
    text = " ".join(question).strip()
    if not text:
        fail("ask a question")
    try:
        result = ai.ask(ai.ollama(current()), text)
    except ai.AIUnavailable as exc:
        fail(str(exc))
    if as_json:
        emit(result)
        return
    typer.echo(result["answer"])
    for b in result["books"]:
        typer.echo(f"  [{b['id']}] {b['title']} — {', '.join(b['authors'])}" + (f" ({b['published_year']})" if b.get("published_year") else ""))
