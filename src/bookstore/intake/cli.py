"""What the intake and enrichment commands share: their settings (with ``--offline``), the provider lookup,
the way they print (JSON, tables, a scan), and their errors as one line and exit code 1, as the
``bookstore`` command has always answered."""

from __future__ import annotations

import functools
import json
import os
import sys
import unicodedata
from contextlib import contextmanager
from typing import Any, Callable, Iterator, NoReturn

import typer

from ..conf import Settings, current
from ..core.errors import DomainError, Unavailable

OFFLINE_HELP = "Use only cached metadata; make no network requests."
JSON_HELP = "Print JSON instead of a table."


def settings(*, offline: bool = False) -> Settings:
    shop = current()
    return shop.override(offline=True) if offline and not shop.offline else shop


@contextmanager
def lookup(shop: Settings) -> Iterator[Any]:
    """A provider lookup for one command run, closed after it."""
    from ..enrich.providers import Lookup

    with Lookup(shop) as found:
        yield found


def fail(message: str) -> NoReturn:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(1)


def errors(func: Callable) -> Callable:
    """Turn the shop's own errors (and a service that is off) into a one-line message and exit code 1."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (DomainError, Unavailable) as exc:
            fail(str(exc))

    return wrapper


def interactive() -> bool:
    """Whether a person is at the terminal: never under CI, where a prompt would wait for ever."""
    return sys.stdin.isatty() and os.environ.get("CI", "").lower() not in ("1", "true", "yes")


def emit(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))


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


def money(value: str | None, what: str) -> int | None:
    from ..core.money import parse

    try:
        return parse(value)
    except ValueError as exc:
        fail(f"{what}: {exc}")


def condition(value: str | None) -> str | None:
    from .transfer import condition as normal

    try:
        return normal(value)
    except ValueError as exc:
        fail(str(exc))


def show_scan(scan: dict[str, Any]) -> None:
    from ..catalog.services import get_book

    parsed = scan["parsed"]
    what = parsed.get("isbn") or " / ".join(x for x in (parsed.get("title"), ", ".join(parsed.get("authors", []))) if x)
    status = scan["status"]
    colour = {"accepted": typer.colors.GREEN, "review": typer.colors.YELLOW, "rejected": typer.colors.RED}.get(status)
    typer.secho(f"scan {scan['id']} [{status}] {what}", fg=colour)
    if scan.get("book_id"):
        book = get_book(scan["book_id"])
        typer.echo(f"  -> book {scan['book_id']}" + (f": {book['title']} — {', '.join(book['authors'])} · in stock {book['stock']['in_stock']}" if book else ""))
    if scan.get("note") and status != "accepted":
        typer.echo(f"  {scan['note']}")
    if status == "review":
        for i, cand in enumerate(scan.get("candidates") or []):
            authors = ", ".join(cand.get("authors") or [])
            extra = " · ".join(str(x) for x in (cand.get("year"), cand.get("isbn13") or cand.get("work_key")) if x)
            typer.echo(f"  [{i}] {cand['score']:.2f}  {cand['title']} — {authors}  ({extra})")


def run_matching(shop: Settings, found: Any, *, limit: int | None, include_review: bool = False) -> dict[str, int]:
    """Match the pending scans (and those in review, with ``include_review``), a line per scan."""
    from .services import process_pending

    def progress(scan: dict[str, Any]) -> None:
        mark = {"accepted": "+", "review": "?", "pending": "…"}.get(scan["status"], " ")
        what = scan["parsed"].get("isbn") or scan["parsed"].get("title") or ", ".join(scan["parsed"].get("authors", []))
        typer.echo(f" {mark} scan {scan['id']}: {what}" + (f"  ({scan['confidence']:.2f})" if scan.get("confidence") is not None else ""))

    tally = process_pending(shop, found, limit=limit, include_review=include_review, progress=progress)
    typer.echo(f"processed {tally['processed']}: {tally.get('accepted', 0)} accepted, {tally.get('review', 0)} to review, {tally.get('pending', 0)} still pending"
               + (f" · {found.requests} request(s), {found.cache_hits} cached" if tally["processed"] else ""))
    return tally


def mirror_or_fail(shop: Settings, why: str) -> Any:
    """The Open Library mirror the settings name, opened, or a one-line error saying ``why`` it is needed."""
    from ..enrich.mirror import Mirror

    if shop.openlibrary_mirror is None:
        fail(why)
    try:
        return Mirror(shop.openlibrary_mirror)
    except FileNotFoundError as exc:
        fail(str(exc))
