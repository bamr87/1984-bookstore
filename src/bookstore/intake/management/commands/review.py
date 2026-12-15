"""``bookstore review``: the review queue, the scans whose match was not certain."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from django_typer.management import Typer

from ....core import isbn as isbnlib
from ... import cli
from ... import services as intake

app = Typer(help="The review queue: scans whose match was not certain.", no_args_is_help=True)


@app.command("list")
@cli.errors
def list_(
    status: str = typer.Option("review", help="review, pending, accepted or rejected."),
    limit: int = typer.Option(50, help="At most this many scans."),
    as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP),
) -> None:
    """Scans waiting for a decision."""
    scans = intake.list_scans(status=status, limit=limit)
    if as_json:
        cli.emit(scans)
        return
    rows = []
    for s in scans:
        best = (s["candidates"] or [{}])[0]
        seen = s["parsed"].get("isbn") or " / ".join(x for x in (s["parsed"].get("title"), ", ".join(s["parsed"].get("authors", []))) if x)
        rows.append({"id": s["id"], "source": s["source"], "seen": seen,
                     "best": f"{best.get('title', '')} — {', '.join(best.get('authors') or [])}" if best else "",
                     "score": f"{s['confidence']:.2f}" if s["confidence"] is not None else ""})
    cli.table(rows, [("id", "SCAN"), ("source", "SOURCE"), ("seen", "SCANNED"), ("best", "BEST MATCH"), ("score", "SCORE")])
    counts = intake.counts()
    typer.echo(f"\n{counts['review']} in review · {counts['pending']} pending · {counts['accepted']} accepted · {counts['rejected']} rejected")


@app.command("show")
@cli.errors
def show(scan_id: int, as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP)) -> None:
    """One scan: what it saw, the raw record, and its ranked candidates."""
    scan = intake.get_scan(scan_id)
    if as_json:
        cli.emit(scan)
        return
    cli.show_scan(scan)
    for key, value in scan["parsed"].items():
        typer.echo(f"    {key}: {value}")
    if isinstance(scan["raw"], dict) and scan["raw"].get("text"):
        typer.echo("    card text: " + " / ".join(str(scan["raw"]["text"]).splitlines()))


@app.command("accept")
@cli.errors
def accept(
    scan_id: int,
    candidate: Optional[int] = typer.Option(None, "--candidate", "-c", help="Which candidate (from `review show`)."),
    title: Optional[str] = typer.Option(None, help="Catalog as this title instead of a candidate."),
    author: Optional[list[str]] = typer.Option(None, "--author", "-a", help="Author; repeat for several."),
    isbn: Optional[str] = typer.Option(None, help="The book's ISBN, when cataloguing as typed."),
    receive: Optional[int] = typer.Option(None, help="Copies to put into stock (default: what the scan asked for)."),
) -> None:
    """Accept a scan into the catalog."""
    manual = {k: v for k, v in {"title": title, "authors": author, "isbn": isbnlib.normalize(isbn) if isbn else None}.items() if v}
    if isbn and not manual.get("isbn"):
        cli.fail(f"not a valid ISBN: {isbn}")
    if receive is not None and not 0 <= receive <= 500:
        cli.fail("--receive must be between 0 and 500")
    result = intake.accept(scan_id, candidate=candidate, manual=manual or None, receive=receive)
    typer.echo(f"scan {scan_id} accepted -> book {result['book_id']}")


@app.command("bulk")
@cli.errors
def bulk(
    min_score: float = typer.Option(0.75, "--min", min=0.5, max=1.0, help="Accept the best candidate of every scan scoring at least this."),
    limit: Optional[int] = typer.Option(None, help="At most this many scans."),
    apply: bool = typer.Option(False, "--apply", help="Accept them (default: only show the plan)."),
) -> None:
    """Accept the best candidate of every scan above a score — check the plan first."""
    plan = intake.accept_best(min_score=min_score, limit=limit, apply=apply)
    cli.table([{**p, "authors": ", ".join(p["authors"]), "score": f"{p['score']:.2f}"} for p in plan],
              [("scan_id", "SCAN"), ("scanned", "SCANNED"), ("title", "WILL BE"), ("authors", "BY"), ("score", "SCORE")], empty="nothing at that score")
    typer.echo(f"\naccepted {len(plan)} scan(s)" if apply else f"\n{len(plan)} scan(s) would be accepted; run again with --apply")


@app.command("reject")
@cli.errors
def reject(scan_id: int, note: Optional[str] = typer.Option(None, help="Why: kept as the scan's note.")) -> None:
    """Set a scan aside (a misread, a duplicate card, not a book)."""
    intake.reject(scan_id, note)
    typer.echo(f"scan {scan_id} rejected")


@app.command("retry")
@cli.errors
def retry(scan_id: int, offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP)) -> None:
    """Match a scan again (after correcting a provider setting, or when it failed offline)."""
    shop = cli.settings(offline=offline)
    with cli.lookup(shop) as found:
        cli.show_scan(intake.retry(shop, found, scan_id))


@app.command("rematch")
@cli.errors
def rematch(
    model: str = typer.Option("qwen2.5:14b", help="The Ollama chat model for the second opinion: not the one that read the cards."),
    scan: Optional[list[int]] = typer.Option(None, "--scan", help="Only this scan (repeatable)."),
    limit: Optional[int] = typer.Option(None, help="At most this many scans this run."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Ask the model, change nothing."),
    offline: bool = typer.Option(False, "--offline", help=cli.OFFLINE_HELP),
    as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP),
) -> None:
    """Ask a language model which book each card in review names, and accept the ones it and the matcher agree on.

    The model reads the card, its reading is searched beside the card's own, and it picks a candidate or
    none. A scan is accepted only when the model is confident, the matcher agrees with the model's reading
    and still sees the card as typed in the book, and the work was in print by the card's date; the rest
    stay in review with the model's pick first. Needs BOOKSTORE_OLLAMA_URL; the local Open Library makes it
    much faster."""
    from ....core.llm import Ollama
    from ...rematch import rematch as run

    shop = cli.settings(offline=offline)
    ollama = Ollama(shop.override(chat_model=model))   # AIUnavailable, when it is off, is a one-line error
    if shop.openlibrary_mirror is None:
        typer.secho("no local Open Library (BOOKSTORE_OPENLIBRARY_MIRROR): searching online, one request a second", fg=typer.colors.YELLOW, err=True)

    def progress(n: int, total: int, r: dict) -> None:
        pick = r.get("pick") or {}
        typer.echo(f"  {n:,}/{total:,} scan {r['scan_id']}: {r['decision']}" + (f" — {pick.get('title')}" if pick else "")
                   + (f" ({r['error']})" if r.get("error") else ""), err=True)

    try:
        with cli.lookup(shop) as found:
            result = run(shop, found, ollama, scan_ids=scan, limit=limit, apply=not dry_run, progress=progress)
    finally:
        ollama.close()
    if as_json:
        cli.emit(result)
        return
    typer.echo(f"{model} on {result['scans']:,} scan(s): {result['accepted']:,} accepted, {result['suggested']:,} with a suggestion, "
               f"{result['none']:,} with no match, {result['failed']:,} failed" + (" (dry run: nothing changed)" if dry_run else ""))


@app.command("reopen")
@cli.errors
def reopen(
    scan: list[int] = typer.Argument(..., help="The accepted scans to send back to review."),
    note: Optional[str] = typer.Option(None, help="Why: kept as the scan's note."),
) -> None:
    """Send accepted scans back to review, detached from their books: wrong matches, or volumes merged into one
    book. A book with nothing else on it (no other card, copy or scanned text) is removed with it."""
    for scan_id in scan:
        result = intake.reopen(scan_id, note=note)
        typer.echo(f"scan {scan_id}: back in review" + (f"; book {result['deleted_book']} removed (nothing else on it)" if result["deleted_book"] else ""))


@app.command("sheet")
@cli.errors
def sheet(
    out: Optional[Path] = typer.Option(None, help="Write here (JSON lines) instead of to the screen."),
    limit: int = typer.Option(10, min=1, max=50, help="Candidate works per card."),
) -> None:
    """Every card in review as a JSON line for an outside reviewer (a person, or a model such as Claude): what the
    card says, the local model's reading and pick, and candidate works with who printed them by the card's date."""
    from ...rematch import review_sheet

    mirror = cli.mirror_or_fail(cli.settings(), "the review sheet needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
    try:
        lines = [json.dumps(card, ensure_ascii=False) for card in review_sheet(mirror, limit=limit)]
    finally:
        mirror.close()
    if out:
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        typer.echo(f"{len(lines):,} card(s) in review written to {out}", err=True)
    else:
        typer.echo("\n".join(lines))


@app.command("verdicts")
@cli.errors
def verdicts(
    path: Path = typer.Argument(..., help='JSON lines: {"scan", "decision": match|none|unsure, "work": "OL…W", "confidence", "reason", "book"}.'),
    reviewer: str = typer.Option(..., help="Who decided, as kept with each verdict (e.g. claude-opus-5-5)."),
    resolution: str = typer.Option("reviewer", help="The resolution an accepted scan records."),
    apply: bool = typer.Option(False, "--apply", help="Write the verdicts; without it, only say what would happen."),
    as_json: bool = typer.Option(False, "--json", help=cli.JSON_HELP),
) -> None:
    """Apply an outside reviewer's verdicts on the cards in review. A match at high or medium confidence is accepted
    when the work is in the mirror and was in print by the card's date; the rest stay in review, noted."""
    from ...rematch import apply_verdicts

    if not path.is_file():
        cli.fail(f"no file {path}")
    lines = [(n, line) for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if line.strip()]
    answers = []
    for n, line in lines:
        try:
            answers.append(json.loads(line))
        except ValueError as exc:
            cli.fail(f"{path} line {n} is not JSON: {exc}")
    mirror = cli.mirror_or_fail(cli.settings(), "applying verdicts needs the Open Library mirror: set BOOKSTORE_OPENLIBRARY_MIRROR")
    try:
        result = apply_verdicts(mirror, answers, reviewer=reviewer, resolution=resolution, apply=apply)
    finally:
        mirror.close()
    if as_json:
        cli.emit(result)
        return
    typer.echo(f"{reviewer} on {len(answers):,} card(s): {result['accepted']:,} accepted, {result['suggested']:,} suggested, "
               f"{result['none']:,} with no match, {result['unsure']:,} unsure" + ("" if apply else " (dry run: pass --apply to write)"))
    for line in result["problems"]:
        typer.echo(f"  {line}")
