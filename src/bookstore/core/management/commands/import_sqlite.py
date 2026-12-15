"""``bookstore import_sqlite PATH``: bring a shop's SQLite database (the 0.1 app's) into Postgres, once, at the
cutover. The runbook is docs/migrating-from-sqlite.md; the import itself is ``core.sqlite_import``.

Exit status: 0 imported and every count matches; 1 imported (or, with ``--dry-run``, checked) but some rows
were left out, listed in the report; 2 nothing imported (refused, or errors found and rolled back).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand

from ...sqlite_import import ImportAborted, ImportRefused, Report, import_sqlite


class Command(TyperCommand):
    help = "Import a 1984 Bookstore SQLite database (schema 8) into this Postgres database, keeping every id."

    def handle(
        self,
        path: Annotated[Path, typer.Argument(help="The SQLite file (opened read-only)")],
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Read, convert and check everything, then roll it all back")] = False,
        replace: Annotated[bool, typer.Option("--replace", help="Empty every shop table first, in the same transaction")] = False,
        as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON")] = False,
    ) -> None:
        def progress(table: str, rows: int, seconds: float) -> None:
            if not as_json:   # with --json, stdout is the report alone and stderr stays quiet
                self.stderr.write(f"  {table}: {rows:,} rows ({seconds:.1f} s)")

        try:
            report = import_sqlite(path, dry_run=dry_run, replace=replace, progress=progress)
        except ImportRefused as exc:
            raise CommandError(f"not imported: {exc}", returncode=2) from exc
        except ImportAborted as exc:
            self._print(exc.report, as_json)
            raise CommandError(f"not imported: {len(exc.report.errors)} error(s) found; everything was rolled back", returncode=2) from exc
        self._print(report, as_json)
        if report.mismatches:
            done = "checked" if dry_run else "imported"
            raise CommandError(f"{done}, but {len(report.mismatches)} count(s) do not match: the rows left out are listed above",
                               returncode=1)

    def _print(self, report: Report, as_json: bool) -> None:
        self.stdout.write(json.dumps(report.as_dict(), indent=2) if as_json else report.text())
