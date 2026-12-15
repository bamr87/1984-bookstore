"""Intake: every scan becomes a record, is matched against the providers, and is either accepted
into the catalog (automatically when the match is certain) or queued for a person to review.

    record()  -> a scan row, status ``pending``         (idempotent per source + source_ref)
    process() -> ``accepted`` (score >= auto_accept) or ``review`` with its ranked candidates
    accept()  -> a candidate, or the scan's own data, becomes a book; copies go into stock if asked
    reject()  -> the scan is set aside; nothing is catalogued

Every change of a scan's status takes the scan's row lock first and checks the status again under
it: the counter, the review page and a batch can all reach for the same scan, and a scan accepted
twice would catalog and stock its book twice.
"""

from __future__ import annotations

import uuid
from typing import Any, Callable

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.utils import timezone

from ..conf import Settings
from ..core.audit import log_event
from ..core.errors import DomainError
from ..core.records import CARD_SOURCES, Candidate, Observation, card_published_by
from ..enrich.matcher import find_candidates
from ..enrich.providers import Lookup
from .models import Scan, ScanStatus

STATUSES = tuple(ScanStatus.values)
SCAN_COLUMNS = ("id", "source", "source_ref", "raw", "parsed", "status", "resolution", "candidates", "confidence", "note",
                "book_id", "created_at", "resolved_at")
NOTE_LENGTH = 500


class IntakeError(DomainError):
    """A scan rule was broken (accepting a scan twice, a candidate it does not have, a scan with nothing to match on)."""


# -- reading ---------------------------------------------------------------------------------------
def scan_dict(scan: Scan) -> dict[str, Any]:
    """A scan as the API, the CLI and the book page have always shown it, with where its image is served
    (a card's page image or an uploaded photo), when it has one."""
    data = {column: getattr(scan, column) for column in SCAN_COLUMNS}
    data["parsed"] = data["parsed"] or {}
    data["candidates"] = data["candidates"] or []
    has_image = bool(scan.image) or bool(isinstance(scan.raw, dict) and scan.raw.get("image"))
    data["image"] = f"/api/v1/scans/{scan.id}/image" if has_image else None
    return data


def get_scan(scan_id: int) -> dict[str, Any]:
    scan = Scan.objects.filter(id=scan_id).first()
    if scan is None:
        raise IntakeError(f"no scan {scan_id}")
    return scan_dict(scan)


def list_scans(*, status: str | None = None, source: str | None = None, after_id: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    if status and status not in STATUSES:
        raise IntakeError(f"status must be one of: {', '.join(STATUSES)}")
    query = Scan.objects.filter(id__gt=after_id)
    if status:
        query = query.filter(status=status)
    if source:
        query = query.filter(source=source)
    return [scan_dict(s) for s in query.order_by("id")[:limit]]


def counts() -> dict[str, int]:
    found = {row["status"]: row["n"] for row in Scan.objects.values("status").annotate(n=Count("id")).order_by()}
    return {status: found.get(status, 0) for status in STATUSES}


# -- recording -------------------------------------------------------------------------------------
def _no_nul(value: Any) -> Any:
    """The value without NUL characters, which OCR text can carry and Postgres refuses in text and JSON."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {(_no_nul(k) if isinstance(k, str) else k): _no_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_no_nul(v) for v in value]
    return value


def store_photo(data: bytes, extension: str) -> str:
    """Keep an uploaded photo in the media storage under a name of the shop's making (never the sender's);
    returns its storage name, for ``record(..., image=name)``."""
    name = timezone.now().strftime("scans/%Y/%m/") + uuid.uuid4().hex + extension
    return default_storage.save(name, ContentFile(data))


def record(obs: Observation, *, image: str | None = None) -> tuple[int, bool]:
    """Store a scan. Returns ``(scan_id, created)``; a known ``(source, source_ref)`` is not stored twice.
    ``image`` is the storage name of the photo the scan was read from (``store_photo``)."""
    if obs.source_ref:
        found = Scan.objects.filter(source=obs.source, source_ref=obs.source_ref).values_list("id", flat=True).first()
        if found:
            return found, False
    if not (obs.isbn or obs.isbn_hint or obs.title or obs.authors):
        raise IntakeError("the scan has no ISBN, title or author to work from")
    scan = Scan(source=obs.source, source_ref=obs.source_ref, raw=_no_nul(obs.raw), parsed=_no_nul(obs.to_dict()), status=ScanStatus.PENDING)
    if image:
        scan.image.name = image
    try:
        with transaction.atomic():
            scan.save()
    except IntegrityError:
        # The same source and reference recorded a moment ago by another request.
        found = Scan.objects.filter(source=obs.source, source_ref=obs.source_ref).values_list("id", flat=True).first()
        if found is None:
            raise
        return found, False
    return scan.id, True


# -- matching --------------------------------------------------------------------------------------
def process(settings: Settings, lookup: Lookup, scan_id: int) -> dict[str, Any]:
    """Match one scan. Certain matches are accepted; the rest wait in review with their candidates."""
    from ..catalog.models import Book

    scan = get_scan(scan_id)
    if scan["status"] not in (ScanStatus.PENDING, ScanStatus.REVIEW):
        return scan
    obs = Observation.from_dict(scan["parsed"])
    if obs.published_by is None and scan["source"] in CARD_SOURCES:
        obs.published_by = published_by_of(scan)   # recorded before the cards' dates counted
    if obs.isbn:
        existing = Book.objects.filter(isbn13=obs.isbn).values_list("id", flat=True).first()
        if existing:
            with transaction.atomic():
                claimed = _lock(scan_id)
                if claimed.status not in (ScanStatus.PENDING, ScanStatus.REVIEW):
                    return scan_dict(claimed)
                return _accept_book(claimed, existing, obs, confidence=1.0, resolution="auto", receive=None)
    errors_before = len(lookup.errors)
    candidates = find_candidates(lookup, obs, good_enough=settings.auto_accept)
    if not candidates and len(lookup.errors) > errors_before:
        Scan.objects.filter(id=scan_id).update(note=f"lookup failed: {lookup.errors[-1]}"[:NOTE_LENGTH])
        return get_scan(scan_id)
    if not candidates and settings.offline:
        Scan.objects.filter(id=scan_id).update(note="offline: no cached answer yet")
        return get_scan(scan_id)
    best = candidates[0] if candidates else None
    with transaction.atomic():
        claimed = _lock(scan_id)
        if claimed.status not in (ScanStatus.PENDING, ScanStatus.REVIEW):
            return scan_dict(claimed)   # resolved by someone else while the providers were asked
        claimed.status = ScanStatus.REVIEW
        claimed.candidates = _no_nul([c.to_dict() for c in candidates])
        claimed.confidence = best.score if best else 0.0
        claimed.note = _review_note(obs, best, settings)[:NOTE_LENGTH]
        claimed.save(update_fields=["status", "candidates", "confidence", "note"])
    if best and best.score >= settings.auto_accept:
        try:
            return accept(scan_id, candidate=0, resolution="auto")
        except IntakeError:
            now = get_scan(scan_id)
            if now["status"] in (ScanStatus.ACCEPTED, ScanStatus.REJECTED):
                return now   # a person resolved it a moment before: theirs stands, and a batch goes on
            raise
    return get_scan(scan_id)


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
    settings: Settings,
    lookup: Lookup,
    *,
    limit: int | None = None,
    include_review: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    statuses = (ScanStatus.PENDING, ScanStatus.REVIEW) if include_review else (ScanStatus.PENDING,)
    query = Scan.objects.filter(status__in=statuses).order_by("id").values_list("id", flat=True)
    ids = list(query[:limit] if limit else query)
    tally = {"processed": 0, "accepted": 0, "review": 0, "pending": 0}
    for scan_id in ids:
        result = process(settings, lookup, scan_id)
        tally["processed"] += 1
        tally[result["status"]] = tally.get(result["status"], 0) + 1
        if progress:
            progress(result)
    return tally


# -- resolving -------------------------------------------------------------------------------------
def _lock(scan_id: int) -> Scan:
    """The scan's row, locked for this transaction. Call inside ``atomic``, then check its status."""
    scan = Scan.objects.select_for_update().filter(id=scan_id).first()
    if scan is None:
        raise IntakeError(f"no scan {scan_id}")
    return scan


def accept(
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
    from ..catalog import services as catalog

    with transaction.atomic():
        scan = _lock(scan_id)
        if scan.status in (ScanStatus.ACCEPTED, ScanStatus.REJECTED):
            raise IntakeError(f"scan {scan_id} is already {scan.status}")
        obs = Observation.from_dict({**(scan.parsed or {}), **({} if manual is None else {k: v for k, v in manual.items() if v not in (None, "")})})
        if candidate is not None:
            options = scan.candidates or []
            if not 0 <= candidate < len(options):
                raise IntakeError(f"scan {scan_id} has {len(options)} candidates; there is no #{candidate}")
            cand = Candidate.from_dict(options[candidate])
            if title:
                cand.title, cand.subtitle = title, None
            if obs.isbn and not cand.isbn13:
                # The person scanned this exact edition; the work-level match keeps that ISBN.
                cand.isbn13 = obs.isbn
            book_id, _ = catalog.upsert_from_candidate(cand, binding=obs.binding, separate=separate)
            return _accept_book(scan, book_id, obs, confidence=cand.score, resolution=resolution, receive=receive)
        if not obs.title:
            raise IntakeError("accepting without a candidate needs a title (pass one in manual)")
        book_id = catalog.find_existing(isbn13=obs.isbn, title=obs.title, authors=obs.authors)
        if book_id is None:
            book_id = catalog.add_book(
                title=obs.title, authors=obs.authors, isbn=obs.isbn, publisher=obs.publisher,
                published_year=obs.year, binding=obs.binding, source=scan.source, verified=False,
            )
        return _accept_book(scan, book_id, obs, confidence=None, resolution=resolution, receive=receive)


def _accept_book(scan: Scan, book_id: int, obs: Observation, *, confidence: float | None, resolution: str, receive: int | None) -> dict[str, Any]:
    """Mark a locked scan accepted onto ``book_id`` and receive its copies. Runs inside the lock's transaction."""
    from ..inventory import services as inventory

    quantity = obs.receive if receive is None else receive
    scan.status, scan.resolution, scan.book_id, scan.resolved_at = ScanStatus.ACCEPTED, resolution, book_id, timezone.now()
    fields = ["status", "resolution", "book", "resolved_at"]
    if confidence is not None:
        scan.confidence = confidence
        fields.append("confidence")
    scan.save(update_fields=fields)
    log_event("scan.accepted", book_id=book_id, scan_id=scan.id, source=scan.source, resolution=resolution)
    if quantity and quantity > 0:
        inventory.receive(
            book_id, quantity=quantity, condition=obs.condition or "good", price_cents=obs.price_cents,
            cost_cents=obs.cost_cents, location=obs.location or obs.section, source=f"scan:{scan.id}",
        )
    return scan_dict(scan)


def reopen(scan_id: int, *, note: str | None = None) -> dict[str, Any]:
    """Send an accepted scan back to review, detached from its book: a wrong match, or one volume merged into
    another's book. The book goes too when nothing else is catalogued on it (no other scan, copy or scanned
    text). Returns the scan, with ``deleted_book`` set when its book went."""
    from ..catalog import services as catalog
    from ..inventory.models import Copy
    from ..library.models import BookText

    with transaction.atomic():
        scan = _lock(scan_id)
        if scan.status != ScanStatus.ACCEPTED:
            raise IntakeError(f"scan {scan_id} is {scan.status}, not accepted: nothing to reopen")
        book_id = scan.book_id
        scan.status, scan.book, scan.resolution, scan.resolved_at = ScanStatus.REVIEW, None, None, None
        scan.note = (note or f"reopened from book {book_id}")[:NOTE_LENGTH]
        scan.save(update_fields=["status", "book", "resolution", "resolved_at", "note"])
        log_event("scan.reopened", book_id=book_id, scan_id=scan_id, note=note)
        deleted = None
        if book_id is not None and not any(model.objects.filter(book_id=book_id).exists() for model in (Scan, Copy, BookText)):
            catalog.delete_book(book_id)
            deleted = book_id
    return {**scan_dict(scan), "deleted_book": deleted}


def reject(scan_id: int, note: str | None = None) -> dict[str, Any]:
    with transaction.atomic():
        scan = _lock(scan_id)
        if scan.status == ScanStatus.ACCEPTED:
            raise IntakeError(f"scan {scan_id} is already accepted")
        scan.status, scan.resolved_at = ScanStatus.REJECTED, timezone.now()
        if note is not None:
            scan.note = note[:NOTE_LENGTH]
        scan.save(update_fields=["status", "resolved_at", "note"])
        log_event("scan.rejected", scan_id=scan_id, note=note)
    return scan_dict(scan)


def retry(settings: Settings, lookup: Lookup, scan_id: int) -> dict[str, Any]:
    """Match a scan again from fresh provider answers (the cache may hold an old "nothing")."""
    requeue(scan_id)
    with lookup.refreshing():
        return process(settings, lookup, scan_id)


def requeue(scan_id: int) -> dict[str, Any]:
    """Send a rejected or reviewed scan back to be matched again."""
    with transaction.atomic():
        scan = _lock(scan_id)
        if scan.status == ScanStatus.ACCEPTED:
            raise IntakeError(f"scan {scan_id} is accepted; nothing to redo")
        scan.status, scan.candidates, scan.confidence, scan.note, scan.resolved_at = ScanStatus.PENDING, None, None, None, None
        scan.save(update_fields=["status", "candidates", "confidence", "note", "resolved_at"])
    return scan_dict(scan)


def accept_best(*, min_score: float, limit: int | None = None, apply: bool = False) -> list[dict[str, Any]]:
    """Scans in review whose best candidate scores at least ``min_score``: the plan, and with
    ``apply`` the acceptance of each. For clearing a large import after spot-checking the plan."""
    query = Scan.objects.filter(status=ScanStatus.REVIEW, confidence__gte=min_score).order_by("-confidence", "id")
    plan = []
    for scan in query[:limit] if limit else query:
        if not scan.candidates:
            continue
        best = scan.candidates[0]
        parsed = scan.parsed or {}
        plan.append({"scan_id": scan.id, "scanned": parsed.get("title") or ", ".join(parsed.get("authors", [])),
                     "title": best["title"], "authors": best.get("authors", []), "score": best["score"], "reason": best.get("reason", "")})
    if apply:
        for step in plan:
            accept(step["scan_id"], candidate=0, resolution="bulk")
    return plan


def ingest(settings: Settings, lookup: Lookup, obs: Observation, *, image: str | None = None) -> dict[str, Any]:
    """Record and match in one step: what the counter scanner and the API's scan endpoint do."""
    scan_id, _ = record(obs, image=image)
    return process(settings, lookup, scan_id)
