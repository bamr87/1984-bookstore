"""Intake: every scan becomes a record, is matched against the providers, and is either accepted
into the catalog (automatically when the match is certain) or queued for a person to review.

    record()  -> a scan row, status ``pending``         (idempotent per source + source_ref)
    process() -> ``accepted`` (score >= auto_accept) or ``review`` with its ranked candidates
    accept()  -> a candidate, or the scan's own data, becomes a book; copies go into stock if asked
    reject()  -> the scan is set aside; nothing is catalogued
"""

from __future__ import annotations

import sqlite3
from typing import Any, Callable

from . import catalog, inventory
from .config import Settings
from .db import dumps, loads, log_event, now, row_dict, transaction
from .enrich import Lookup, find_candidates
from .models import CARD_SOURCES, Candidate, Observation, card_published_by


class IntakeError(ValueError):
    pass


def record(conn: sqlite3.Connection, obs: Observation) -> tuple[int, bool]:
    """Store a scan. Returns ``(scan_id, created)``; a known ``(source, source_ref)`` is not stored twice."""
    if obs.source_ref:
        row = conn.execute("SELECT id FROM scans WHERE source = ? AND source_ref = ?", (obs.source, obs.source_ref)).fetchone()
        if row:
            return int(row["id"]), False
    if not (obs.isbn or obs.isbn_hint or obs.title or obs.authors):
        raise IntakeError("the scan has no ISBN, title or author to work from")
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO scans (source, source_ref, raw, parsed, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (obs.source, obs.source_ref, dumps(obs.raw), dumps(obs.to_dict()), now()),
        )
    return int(cur.lastrowid), True


def get_scan(conn: sqlite3.Connection, scan_id: int) -> dict[str, Any]:
    scan = row_dict(conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone())
    if scan is None:
        raise IntakeError(f"no scan {scan_id}")
    scan["parsed"] = loads(scan["parsed"], {})
    scan["raw"] = loads(scan["raw"])
    scan["candidates"] = loads(scan["candidates"], [])
    return scan


def list_scans(conn: sqlite3.Connection, *, status: str | None = None, source: str | None = None, after_id: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    clauses, params = ["id > ?"], [after_id]
    if status:
        clauses.append("status = ?")
        params.append(status)
    if source:
        clauses.append("source = ?")
        params.append(source)
    rows = conn.execute(f"SELECT id FROM scans WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?", (*params, limit)).fetchall()
    return [get_scan(conn, r["id"]) for r in rows]


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    found = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM scans GROUP BY status")}
    return {status: found.get(status, 0) for status in ("pending", "review", "accepted", "rejected")}


def process(conn: sqlite3.Connection, settings: Settings, lookup: Lookup, scan_id: int) -> dict[str, Any]:
    """Match one scan. Certain matches are accepted; the rest wait in review with their candidates."""
    scan = get_scan(conn, scan_id)
    if scan["status"] not in ("pending", "review"):
        return scan
    obs = Observation.from_dict(scan["parsed"])
    if obs.published_by is None and scan["source"] in CARD_SOURCES:
        obs.published_by = published_by_of(scan)   # recorded before the cards' dates counted
    if obs.isbn:
        existing = conn.execute("SELECT id FROM books WHERE isbn13 = ?", (obs.isbn,)).fetchone()
        if existing:
            return _accept_book(conn, scan, int(existing["id"]), obs, confidence=1.0, resolution="auto", receive=None)
    errors_before = len(lookup.errors)
    candidates = find_candidates(lookup, obs, good_enough=settings.auto_accept)
    if not candidates and len(lookup.errors) > errors_before:
        conn.execute("UPDATE scans SET note = ? WHERE id = ?", (f"lookup failed: {lookup.errors[-1]}"[:500], scan_id))
        return get_scan(conn, scan_id)
    if not candidates and settings.offline:
        conn.execute("UPDATE scans SET note = 'offline: no cached answer yet' WHERE id = ?", (scan_id,))
        return get_scan(conn, scan_id)
    best = candidates[0] if candidates else None
    with transaction(conn):
        conn.execute(
            "UPDATE scans SET status = 'review', candidates = ?, confidence = ?, note = ? WHERE id = ?",
            (dumps([c.to_dict() for c in candidates]), best.score if best else 0.0, _review_note(obs, best, settings), scan_id),
        )
    if best and best.score >= settings.auto_accept:
        return accept(conn, scan_id, candidate=0, resolution="auto")
    return get_scan(conn, scan_id)


def published_by_of(scan: dict[str, Any]) -> int:
    """The latest year a carded scan's book can have been published, from the card's receipts when kept."""
    card = (scan.get("raw") or {}).get("card") or {}
    years = [int(str(r.get("date_iso"))[:4]) for r in card.get("received") or [] if str(r.get("date_iso") or "")[:4].isdigit()]
    return card_published_by(years)


def _review_note(obs: Observation, best: Candidate | None, settings: Settings) -> str:
    if best is None:
        return "no provider knows this ISBN" if obs.isbn else "no candidates found"
    if best.score < settings.review_floor:
        return f"weak match ({best.score:.2f}): {best.reason}"
    return f"best match {best.score:.2f}: {best.reason}"


def process_pending(
    conn: sqlite3.Connection,
    settings: Settings,
    lookup: Lookup,
    *,
    limit: int | None = None,
    include_review: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    statuses = ("pending", "review") if include_review else ("pending",)
    marks = ",".join("?" * len(statuses))
    sql = f"SELECT id FROM scans WHERE status IN ({marks}) ORDER BY id" + (" LIMIT ?" if limit else "")
    ids = [r["id"] for r in conn.execute(sql, (*statuses, limit) if limit else statuses)]
    tally = {"processed": 0, "accepted": 0, "review": 0, "pending": 0}
    for scan_id in ids:
        result = process(conn, settings, lookup, scan_id)
        tally["processed"] += 1
        tally[result["status"]] = tally.get(result["status"], 0) + 1
        if progress:
            progress(result)
    return tally


def accept(
    conn: sqlite3.Connection,
    scan_id: int,
    *,
    candidate: int | None = None,
    manual: dict[str, Any] | None = None,
    receive: int | None = None,
    resolution: str = "manual",
    separate: bool = False,
    title: str | None = None,
) -> dict[str, Any]:
    """Resolve a scan into the catalog.

    ``candidate`` picks one of the scan's ranked candidates; without one, the scan's own data (or
    ``manual`` overrides: title, authors, isbn, publisher) becomes an unverified catalog entry.
    ``receive`` overrides how many copies go into stock (default: what the scan asked for).
    ``separate`` and ``title`` catalog one volume of a set as a book of its own, under its own title, even
    when Open Library records the whole set as one work.
    """
    scan = get_scan(conn, scan_id)
    if scan["status"] in ("accepted", "rejected"):
        raise IntakeError(f"scan {scan_id} is already {scan['status']}")
    obs = Observation.from_dict({**scan["parsed"], **({} if manual is None else {k: v for k, v in manual.items() if v not in (None, "")})})
    with transaction(conn):
        if candidate is not None:
            options = scan["candidates"]
            if not 0 <= candidate < len(options):
                raise IntakeError(f"scan {scan_id} has {len(options)} candidates; there is no #{candidate}")
            cand = Candidate.from_dict(options[candidate])
            if title:
                cand.title, cand.subtitle = title, None
            if obs.isbn and not cand.isbn13:
                # The person scanned this exact edition; the work-level match keeps that ISBN.
                cand.isbn13 = obs.isbn
            book_id, _ = catalog.upsert_from_candidate(conn, cand, binding=obs.binding, separate=separate)
            return _accept_book(conn, scan, book_id, obs, confidence=cand.score, resolution=resolution, receive=receive)
        if not obs.title:
            raise IntakeError("accepting without a candidate needs a title (pass one in manual)")
        book_id = catalog.find_existing(conn, isbn13=obs.isbn, title=obs.title, authors=obs.authors)
        if book_id is None:
            book_id = catalog.add_book(
                conn, title=obs.title, authors=obs.authors, isbn=obs.isbn, publisher=obs.publisher,
                published_year=obs.year, binding=obs.binding, source=scan["source"], verified=False,
            )
        return _accept_book(conn, scan, book_id, obs, confidence=None, resolution=resolution, receive=receive)


def _accept_book(conn: sqlite3.Connection, scan: dict[str, Any], book_id: int, obs: Observation, *, confidence: float | None, resolution: str, receive: int | None) -> dict[str, Any]:
    quantity = obs.receive if receive is None else receive
    with transaction(conn):
        conn.execute(
            "UPDATE scans SET status = 'accepted', resolution = ?, book_id = ?, confidence = COALESCE(?, confidence), resolved_at = ? WHERE id = ?",
            (resolution, book_id, confidence, now(), scan["id"]),
        )
        log_event(conn, "scan.accepted", book_id=book_id, scan_id=scan["id"], source=scan["source"], resolution=resolution)
        if quantity and quantity > 0:
            inventory.receive(
                conn, book_id, quantity=quantity, condition=obs.condition or "good", price_cents=obs.price_cents,
                cost_cents=obs.cost_cents, location=obs.location or obs.section, source=f"scan:{scan['id']}",
            )
    return get_scan(conn, scan["id"])


def reopen(conn: sqlite3.Connection, scan_id: int, *, note: str | None = None) -> dict[str, Any]:
    """Send an accepted scan back to review, detached from its book: a wrong match, or one volume merged into
    another's book. The book goes too when nothing else is catalogued on it (no other scan, copy or scanned
    text). Returns the scan, with ``deleted_book`` set when its book went."""
    scan = get_scan(conn, scan_id)
    if scan["status"] != "accepted":
        raise IntakeError(f"scan {scan_id} is {scan['status']}, not accepted: nothing to reopen")
    book_id = scan["book_id"]
    deleted = None
    with transaction(conn):
        conn.execute("UPDATE scans SET status = 'review', book_id = NULL, resolution = NULL, resolved_at = NULL, note = ? WHERE id = ?",
                     ((note or f"reopened from book {book_id}")[:500], scan_id))
        log_event(conn, "scan.reopened", book_id=book_id, scan_id=scan_id, note=note)
        if book_id is not None and not any(conn.execute(f"SELECT 1 FROM {table} WHERE book_id = ? LIMIT 1", (book_id,)).fetchone()
                                           for table in ("scans", "copies", "book_texts")):
            catalog.delete_book(conn, book_id)
            deleted = book_id
    return {**get_scan(conn, scan_id), "deleted_book": deleted}


def reject(conn: sqlite3.Connection, scan_id: int, note: str | None = None) -> dict[str, Any]:
    scan = get_scan(conn, scan_id)
    if scan["status"] == "accepted":
        raise IntakeError(f"scan {scan_id} is already accepted")
    with transaction(conn):
        conn.execute("UPDATE scans SET status = 'rejected', note = COALESCE(?, note), resolved_at = ? WHERE id = ?", (note, now(), scan_id))
        log_event(conn, "scan.rejected", scan_id=scan_id, note=note)
    return get_scan(conn, scan_id)


def retry(conn: sqlite3.Connection, settings: Settings, lookup: Lookup, scan_id: int) -> dict[str, Any]:
    """Match a scan again from fresh provider answers (the cache may hold an old "nothing")."""
    requeue(conn, scan_id)
    with lookup.refreshing():
        return process(conn, settings, lookup, scan_id)


def requeue(conn: sqlite3.Connection, scan_id: int) -> dict[str, Any]:
    """Send a rejected or reviewed scan back to be matched again."""
    scan = get_scan(conn, scan_id)
    if scan["status"] == "accepted":
        raise IntakeError(f"scan {scan_id} is accepted; nothing to redo")
    conn.execute("UPDATE scans SET status = 'pending', candidates = NULL, confidence = NULL, note = NULL, resolved_at = NULL WHERE id = ?", (scan_id,))
    return get_scan(conn, scan_id)


def accept_best(conn: sqlite3.Connection, *, min_score: float, limit: int | None = None, apply: bool = False) -> list[dict[str, Any]]:
    """Scans in review whose best candidate scores at least ``min_score``: the plan, and with
    ``apply`` the acceptance of each. For clearing a large import after spot-checking the plan."""
    sql = "SELECT id FROM scans WHERE status = 'review' AND confidence >= ? ORDER BY confidence DESC, id" + (" LIMIT ?" if limit else "")
    plan = []
    for row in conn.execute(sql, (min_score, limit) if limit else (min_score,)).fetchall():
        scan = get_scan(conn, row["id"])
        if not scan["candidates"]:
            continue
        best = scan["candidates"][0]
        plan.append({"scan_id": scan["id"], "scanned": scan["parsed"].get("title") or ", ".join(scan["parsed"].get("authors", [])),
                     "title": best["title"], "authors": best.get("authors", []), "score": best["score"], "reason": best.get("reason", "")})
    if apply:
        for step in plan:
            accept(conn, step["scan_id"], candidate=0, resolution="bulk")
    return plan


def ingest(conn: sqlite3.Connection, settings: Settings, lookup: Lookup, obs: Observation) -> dict[str, Any]:
    """Record and match in one step: what the counter scanner and the API's scan endpoint do."""
    scan_id, _ = record(conn, obs)
    return process(conn, settings, lookup, scan_id)
