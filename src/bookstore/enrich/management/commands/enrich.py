"""``bookstore enrich``: fill books from the Open Library mirror and rank the editions their cards point to."""

from __future__ import annotations

from typing import Any, Optional

import typer
from django_typer.management import Typer

from ....intake import cli
from ...editions import enrich_all

app = Typer(help="Fill books' gaps from the Open Library mirror, and rank the editions each inventory card points to.")


@app.command()
@cli.errors
def enrich(
    cards_only: bool = typer.Option(False, "--cards-only", help="Only books that came from inventory cards."),
    limit: Optional[int] = typer.Option(None, help="Stop after this many books."),
) -> None:
    """Fill books' gaps (description, subjects, cover, first year) from the Open Library mirror, and rank
    the editions each inventory card points to."""
    mirror = cli.mirror_or_fail(cli.settings(), "enrich needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR (see bookstore mirror build)")

    def progress(changed: dict[str, Any]) -> None:
        era = changed.get("era") or {}
        bits = [f"filled {', '.join(changed['filled'])}" if changed.get("filled") else "",
                f"probable ISBN {changed['probable_isbn']}" if changed.get("probable_isbn") else "",
                f"moved to the earlier record {era['work_key']}" if era.get("work_key") else "",
                f"first published {era['published_year'] or 'unknown'} (not after its card)" if "published_year" in era else ""]
        if any(bits):
            typer.echo(f"  book {changed['book_id']}: " + "; ".join(b for b in bits if b))

    try:
        tally = enrich_all(mirror, only_cards=cards_only, limit=limit, progress=progress)
    finally:
        mirror.close()
    typer.echo(f"enriched {tally['books']} book(s): {tally['filled']} filled in, {tally['with_editions']} with editions ranked, "
               f"{tally['probable_edition']} with a probable edition, {tally['probable_isbn']} of them with its ISBN; "
               f"{tally['earlier_record']} moved off a later record of their work, {tally['year_corrected']} first years corrected")
