"""``bookstore graph``: Open Library and the shop as a property graph (Neo4j) for retrieval and AI."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Optional

import typer
from django_typer.management import Typer

from .... import graph as graphlib
from ....conf import current
from ....market import services as market
from ... import ai
from ...cli import fail

app = Typer(help="Open Library and the shop as a property graph (Neo4j) for retrieval and AI.", no_args_is_help=True)


def _mirror() -> Any:
    mirror = market.open_mirror(current())
    if mirror is None:
        fail("no mirror: set BOOKSTORE_OPENLIBRARY_MIRROR to a file built by bookstore mirror build")
    return mirror


def _graph() -> graphlib.Graph:
    try:
        return graphlib.connect(current())
    except graphlib.GraphUnavailable as exc:
        fail(str(exc))


@app.command("export")
def export(
    out: Annotated[Path, typer.Argument(help="Folder for the CSVs (nodes/, relationships/).")],
    shop: Annotated[bool, typer.Option(help="Include the shop's catalog, cards and probable editions (else: graph sync-shop later).")] = False,
) -> None:
    """Write Open Library (from the mirror) and the shop as CSVs for `neo4j-admin database import`."""
    counts = graphlib.export(_mirror().path, out, shop=shop, progress=typer.echo)
    typer.echo(f"{sum(counts.values()):,} rows in {len(counts)} files; load them with tools/graph/load_neo4j.sh {out}")


@app.command("sync-shop")
def sync_shop() -> None:
    """Rewrite the graph's shop layer (books, cards, shelf sections, probable editions, chapters) from the catalog."""
    g = _graph()
    try:
        counts = graphlib.sync_shop(g)
    finally:
        g.close()
    typer.echo(f"shop layer: {counts['books']} books, {counts['cards']} cards, {counts['sections']} sections, {counts['editions']} edition links, "
               f"{counts['chapters']} chapters")


@app.command("schema")
def schema(dims: Annotated[int, typer.Option(help="Embedding dimensions (nomic-embed-text: 768).", min=1, max=4096)] = 768) -> None:
    """Create the graph's indexes: lookups, full-text over titles, authors, subjects and publishers, and the vector index."""
    g = _graph()
    try:
        for name in graphlib.create_schema(g, dims=dims):
            typer.echo(f"  {name}")
    finally:
        g.close()


@app.command("embed")
def embed(
    min_editions: Annotated[int, typer.Option(help="Also embed every work published in at least this many editions (0: none).", min=0)] = 20,
    limit: Annotated[Optional[int], typer.Option(help="At most this many works.", min=1)] = None,
) -> None:
    """Embed works into the graph's vector index: the shop's, their authors' others, then the most-published."""
    mirror = _mirror()
    try:
        ollama = ai.ollama(current())
    except ai.AIUnavailable as exc:
        fail(str(exc))
    g = _graph()
    try:
        ids = graphlib.works_to_embed(mirror, shop=True, min_editions=min_editions, limit=limit)
        typer.echo(f"{len(ids):,} works to embed")
        n = graphlib.embed_works(g, mirror, ollama, ids,
                                 progress=lambda done, total: typer.echo(f"  {done:,}/{total:,}") if done % 5120 < 64 or done == total else None)
    except ai.AIUnavailable as exc:
        fail(str(exc))
    finally:
        g.close()
    typer.echo(f"embedded {n:,} works")
