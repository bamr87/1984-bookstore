"""What the market and library commands share: a one-line error, JSON output and plain tables."""

from __future__ import annotations

import json
import unicodedata
from datetime import date, datetime
from typing import Any, NoReturn

import typer

from ..core.audit import iso


def fail(message: str) -> NoReturn:
    """Say what went wrong on one line and exit 1 (no traceback: the shop's own errors are not bugs)."""
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def plain(value: Any) -> Any:
    """Data as JSON can carry it: datetimes as ISO-8601 UTC text (ids stay numbers, as the CLI has always printed them)."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def emit(data: Any) -> None:
    typer.echo(json.dumps(plain(data), indent=2, ensure_ascii=False, default=str))


def day(value: datetime | str | None) -> str:
    """A date as YYYY-MM-DD, from a datetime or ISO text."""
    if isinstance(value, datetime):
        return (iso(value) or "")[:10]
    return (value or "")[:10]


def table(rows: list[dict[str, Any]], columns: list[tuple[str, str]], *, empty: str = "(nothing)") -> None:
    if not rows:
        typer.echo(empty)
        return
    # composed (NFC), so a decomposed accent, as Open Library stores some, pads as the one letter it shows as
    cells = [[("" if r.get(k) is None else unicodedata.normalize("NFC", str(r.get(k)))) for k, _ in columns] for r in rows]
    widths = [min(max(len(h), *(len(c[i]) for c in cells)), 60) for i, (_, h) in enumerate(columns)]
    typer.echo("  ".join(h.ljust(w) for (_, h), w in zip(columns, widths, strict=True)))
    typer.echo("  ".join("-" * w for w in widths))
    for row in cells:
        typer.echo("  ".join((c if len(c) <= w else c[: w - 1] + "…").ljust(w) for c, w in zip(row, widths, strict=True)))
