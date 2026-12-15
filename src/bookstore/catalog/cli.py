"""What the shop's management commands share: plain tables, ``--json`` output, money as typed, and the
platform's own errors as one line (``error: ...``) and exit status 1 rather than a traceback."""

from __future__ import annotations

import functools
import json
import unicodedata
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, NoReturn

import typer

from ..core.audit import iso
from ..core.errors import DomainError, Unavailable
from ..core.money import fmt
from ..core.money import parse as parse_money

JsonOption = Annotated[bool, typer.Option("--json", help="Print JSON instead of a table.")]


def fail(message: str) -> NoReturn:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(_plain(value)) if isinstance(value, (datetime, date, Decimal)) else str(value)
    # composed (NFC), so a decomposed accent, as Open Library stores some, pads as the one letter it shows as
    return unicodedata.normalize("NFC", text)


def emit(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=_plain))


def table(rows: list[dict[str, Any]], columns: list[tuple[str, str]], *, empty: str = "(nothing)") -> None:
    if not rows:
        typer.echo(empty)
        return
    cells = [[_cell(r.get(k)) for k, _ in columns] for r in rows]
    widths = [min(max(len(h), *(len(c[i]) for c in cells)), 60) for i, (_, h) in enumerate(columns)]
    typer.echo("  ".join(h.ljust(w) for (_, h), w in zip(columns, widths, strict=True)))
    typer.echo("  ".join("-" * w for w in widths))
    for row in cells:
        typer.echo("  ".join((c if len(c) <= w else c[: w - 1] + "…").ljust(w) for c, w in zip(row, widths, strict=True)))


def currency() -> str:
    from ..conf import current

    return current().currency


def show_money(cents: int | None) -> str:
    """Cents as the shop writes them ("$4.50"); "—" for none."""
    return fmt(cents, currency())


def money(value: str | None, what: str) -> int | None:
    """A typed amount ("3.50") as cents, or a clean error."""
    try:
        return parse_money(value)
    except ValueError as exc:
        fail(f"{what}: {exc}")


def errors(func):
    """Turn the platform's own errors (a broken rule, a missing thing, a service that is off) into a
    one-line message and exit status 1."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (DomainError, Unavailable) as exc:
            fail(str(exc))

    return wrapper
