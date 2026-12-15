"""``bookstore import``: bring records in as scans, to be matched and reviewed like anything scanned."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Optional

import typer
from django_typer.management import Typer

from ... import cli, transfer
from ... import services as intake

app = Typer(help="Bring records in: spreadsheets, digitized inventory cards, Document AI card scans, the 2023 legacy data.",
            no_args_is_help=True)


def _record_all(items: Iterable[tuple[Any, Any]], label: str) -> dict[str, int]:
    tally = {"new": 0, "known": 0, "errors": 0, "skipped": 0}
    for where, obs in items:
        if obs is None:
            tally["skipped"] += 1
            continue
        if isinstance(obs, Exception):
            tally["errors"] += 1
            typer.secho(f"  {label} {where}: {obs}", fg=typer.colors.RED, err=True)
            continue
        try:
            _, created = intake.record(obs)
        except intake.IntakeError as exc:
            tally["errors"] += 1
            typer.secho(f"  {label} {where}: {exc}", fg=typer.colors.RED, err=True)
            continue
        tally["new" if created else "known"] += 1
    return tally


def _after_import(tally: dict[str, int], process: bool, offline: bool) -> None:
    typer.echo(f"recorded {tally['new']} new scan(s); {tally['known']} already known; {tally['errors']} error(s)"
               + (f"; {tally['skipped']} blank page(s) skipped" if tally.get("skipped") else ""))
    if process and tally["new"]:
        shop = cli.settings(offline=offline)
        with cli.lookup(shop) as found:
            cli.run_matching(shop, found, limit=None)
    elif tally["new"]:
        typer.echo("match them with: bookstore process")


def _folder(path: Path) -> Path:
    if not path.is_dir():
        cli.fail(f"no folder {path}")
    return path


@app.command("csv")
@cli.errors
def import_csv(
    path: Path = typer.Argument(..., help="The spreadsheet, as CSV."),
    map_: Optional[list[str]] = typer.Option(None, "--map", help="COLUMN=field, e.g. 'Book Name=title'. Fields: isbn title authors publisher year binding price cost quantity condition location section notes ref."),
    receive: bool = typer.Option(False, help="Put each row's quantity (default 1) into stock when its scan is accepted."),
    process: bool = typer.Option(False, help="Match the new records now."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
) -> None:
    """A spreadsheet of books (ISBN and/or title, author, price, quantity …)."""
    if not path.is_file():
        cli.fail(f"no file {path}")
    mapping = dict(m.split("=", 1) for m in map_ or [] if "=" in m)
    unknown = sorted(set(mapping.values()) - set(transfer.FIELDS))
    if unknown:
        cli.fail(f"--map names unknown fields: {', '.join(unknown)} (known: {' '.join(transfer.FIELDS)})")
    rows = transfer.rows_to_observations(transfer.read_csv(path), source="csv", ref_prefix=path.name, mapping=mapping, receive=receive)
    _after_import(_record_all(rows, "row"), process, offline)


@app.command("cards")
@cli.errors
def import_cards(
    folder: Path = typer.Argument(..., help="The digitized cards: a folder holding json/page-NNNN.json (tools/digitize output)."),
    process: bool = typer.Option(False, help="Match the new records now."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
) -> None:
    """Digitized inventory cards: each card's title, author, publisher, binding, prices and history."""
    from ....scan.cards import iter_folder

    _after_import(_record_all(((p.name, o) for p, o in iter_folder(_folder(folder))), "page"), process, offline)


@app.command("docai")
@cli.errors
def import_docai(
    folder: Path = typer.Argument(..., help="A folder of Google Document AI JSON files (one per scanned inventory card)."),
    receive: bool = typer.Option(False, help="Put each card's quantity into stock (at its price) when accepted."),
    process: bool = typer.Option(False, help="Match the new records now."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
) -> None:
    """A folder of Google Document AI JSON files (one per scanned inventory card)."""
    from ....scan.docai import iter_folder

    _after_import(_record_all(((p.name, o) for p, o in iter_folder(_folder(folder), receive=receive)), "file"), process, offline)


@app.command("legacy")
@cli.errors
def import_legacy(
    path: Path = typer.Argument(Path("legacy/verified_output.csv"), help="The 2023 verified_output.csv."),
    process: bool = typer.Option(False, help="Match the new records now (3,500 rows: about an hour at the polite request rate)."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
) -> None:
    """The 2023 pipeline's output: every row re-matched, its old ISBN treated as a hint only."""
    if not path.is_file():
        cli.fail(f"no file {path}")
    _after_import(_record_all(transfer.legacy_observations(path), "row"), process, offline)
