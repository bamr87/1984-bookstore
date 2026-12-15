"""A second opinion on the inventory cards waiting in review, from a local language model.

The matcher compares a card's title and author with Open Library's works by string similarity. It
stumbles where a reader would not: initials written "Lawrence, DH", two authors joined by "&", title
and author typed in each other's places, an abbreviated or misread title. For each card in review a
language model (``--model``, a different one from the vision model that read the cards):

1. reads what the card says and names the book: its title, its authors as people's names, its
   publisher;
2. that reading is searched in the local Open Library beside the card's own, and every candidate is
   scored both against the card as typed and against the reading (a work first published after the
   card's date costs a lot either way: see ``core.records.CARD_YEARS``);
3. picks the candidate that is the card's book, or none.

A scan is accepted only on two keys. The model picks a candidate with high or medium confidence;
the matcher scores it at least ``auto_accept`` against the model's reading and at least
``review_floor`` against the card as typed, so a model cannot talk a card into a book it does not
resemble; and the work was in print by the card's date. Otherwise the scan stays in review with the
model's pick first and its reason in the note. Every verdict is kept in ``scan_rematches``
(``ScanRematch``). A scan someone resolves while the model is thinking is left as they resolved it.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from typing import Any, Callable

from django.db import transaction

from ..conf import Settings
from ..core.audit import log_event
from ..core.llm import AIUnavailable, Ollama
from ..core.records import CARD_SOURCES, Candidate, Observation
from ..enrich.matcher import find_candidates, score
from ..enrich.providers import Lookup
from . import services as intake
from .models import Scan, ScanRematch, ScanStatus

MAX_CANDIDATES = 6

READ_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "authors": {"type": "array", "items": {"type": "string"}},
        "publisher": {"type": ["string", "null"]},
        "swapped": {"type": "boolean"},
    },
    "required": ["title", "authors", "publisher", "swapped"],
}
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "choice": {"type": "integer"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["choice", "confidence", "reason"],
}

READ_SYSTEM = """You read entries from a bookshop's inventory cards, typed between 1978 and 1984. Each card names one book: its title, its author, its publisher, a price and a binding. The text was read from a photo, so it can have OCR errors, abbreviations, words run together, a note added to the title, or the title and the author in each other's places.

"other_text" holds other lines read from the card: they can finish a title the card cut short, or name a second author.

Say which book the card names:
- title: the book's title as it is published, with a subtitle after a colon if the card has one. Fix OCR errors and expand abbreviations only when you are sure. Drop notes that are not part of the title (prices, "2 copies", shelf marks). Use only words that are on the card: never add a subtitle or a word of your own.
- authors: each author, editor or translator as a separate person's name in "First Last" form. Rewrite the card's "Last, First" and split names it joins with "&" or "and": "Lawrence, DH" is "D. H. Lawrence", and "Nowak & Durrant" is two people, "Nowak" and "Durrant". A company or publisher is not an author. Empty when the card names none.
- publisher: the publisher's usual name if you recognize the card's abbreviation ("U. of Wash." is "University of Washington Press"), else as the card has it, or null.
- swapped: true when the card has the title where the author belongs, or the reverse. Then the title is what the card typed as the author, and the author what it typed as the title.

Never invent a book or a title. When you are unsure of a word, keep the card's reading."""

JUDGE_SYSTEM = """You decide which catalog record, if any, is the book on a bookshop inventory card typed between 1978 and 1984. The shop's copy was printed by {by}.

A record is the card's book only when it is the same work: the same title and the same author. Allow for abbreviations, OCR errors, names written "Last, First" or with initials, and a subtitle on one side only: the catalog often records just the main title, so a record titled "Style" by the card's author is the card's "STYLE An Anti-Textbook". These are not the card's book: a different book with a similar title, a book about the author, a book by someone else on the same subject, an anthology that merely includes the work, and a record whose first edition came after {by}.

Answer with the number of the matching record, or 0 when none matches. Confidence: high when title and author clearly agree; medium when they agree but the card is garbled or abbreviated; low when you are guessing."""


def card_facts(scan: dict[str, Any]) -> dict[str, Any]:
    """What the card says, as the model is shown it."""
    card = (scan.get("raw") or {}).get("card") or {}
    parsed = scan.get("parsed") or {}
    facts = {
        "title": parsed.get("title"), "authors": parsed.get("authors"),
        "publisher": card.get("publisher") or parsed.get("publisher"), "supplier": card.get("source"),
        "binding": card.get("binding"), "list_price": card.get("list_price"), "shelf_section": card.get("section"),
        "code": card.get("code"), "other_text": card.get("other_text"), "struck_out": card.get("struck_out"),
    }
    return {k: v for k, v in facts.items() if v}


def read(ollama: Ollama, facts: dict[str, Any]) -> dict[str, Any]:
    data = json.loads(ollama.chat(READ_SYSTEM, json.dumps(facts, ensure_ascii=False), schema=READ_SCHEMA, temperature=0))
    authors = [a.strip() for a in data.get("authors") or [] if isinstance(a, str) and a.strip()][:6]
    return {"title": str(data.get("title") or "").strip(), "authors": authors,
            "publisher": (str(data["publisher"]).strip() or None) if data.get("publisher") else None, "swapped": bool(data.get("swapped"))}


def _record(lookup: Lookup, cand: Candidate, by: int | None) -> str:
    """A candidate as the model is shown it: the work, and who printed it by the card's date."""
    bits = [f"Title: {cand.title}" + (f": {cand.subtitle}" if cand.subtitle else ""),
            f"Authors: {', '.join(cand.authors) or 'none recorded'}"]
    if cand.year:
        bits.append(f"first published {cand.year}")
    if cand.edition_count:
        bits.append(f"{cand.edition_count} editions")
    mirror = lookup.mirror
    if mirror is not None and cand.work_key:
        houses = Counter(p for e in mirror.editions(cand.work_key, limit=400) if not (by and e.year and e.year > by) for p in e.publishers)
        if houses:
            bits.append(f"publishers by {by or 'now'}: {', '.join(h for h, _ in houses.most_common(4))}")
    return "; ".join(bits)


def judge(ollama: Ollama, lookup: Lookup, facts: dict[str, Any], reading: dict[str, Any], cands: list[Candidate], by: int | None) -> dict[str, Any]:
    records = "\n".join(f"{i}. {_record(lookup, c, by)}" for i, c in enumerate(cands, 1))
    user = (f"The card: {json.dumps(facts, ensure_ascii=False)}\n"
            f"How it reads: {json.dumps(reading, ensure_ascii=False)}\n\nRecords:\n{records}")
    data = json.loads(ollama.chat(JUDGE_SYSTEM.format(by=by or "today"), user, schema=JUDGE_SCHEMA, temperature=0))
    choice = data.get("choice")
    confidence = data.get("confidence") if data.get("confidence") in ("high", "medium", "low") else "low"
    return {"choice": choice if isinstance(choice, int) and 0 <= choice <= len(cands) else 0, "confidence": confidence,
            "reason": str(data.get("reason") or "").strip()[:400]}


def _key(cand: Candidate) -> str:
    return cand.work_key or cand.isbn13 or f"{cand.title}|{','.join(cand.authors)}"


def rematch_scan(settings: Settings, lookup: Lookup, ollama: Ollama, scan_id: int, *, apply: bool = True) -> dict[str, Any]:
    """One card in review: the model's reading, the candidates, its verdict, and what came of it."""
    scan = intake.get_scan(scan_id)
    if scan["status"] != ScanStatus.REVIEW:
        return {"scan_id": scan_id, "decision": "skipped", "status": scan["status"]}
    model = ollama.chat_model
    obs = Observation.from_dict(scan["parsed"])
    if obs.published_by is None and scan["source"] in CARD_SOURCES:
        obs.published_by = intake.published_by_of(scan)
    by = obs.published_by
    facts = card_facts(scan)
    try:
        reading = read(ollama, facts)
        seen = replace(obs, title=reading["title"] or obs.title, authors=reading["authors"] or obs.authors,
                       publisher=reading["publisher"] or obs.publisher)
        pool: dict[str, Candidate] = {}
        found = [Candidate.from_dict(c) for c in scan["candidates"] or []]
        # the reading as a search, once under each author it names (a card can list the wrong one first)
        for first in seen.authors[:3] or [None]:
            ask = replace(seen, authors=[first, *[a for a in seen.authors if a != first]]) if first else seen
            found += find_candidates(lookup, ask, limit=8, good_enough=settings.auto_accept)
        for cand in found:
            pool.setdefault(_key(cand), cand)
        scored = []
        for cand in pool.values():
            typed, typed_why = score(obs, cand)
            as_read, read_why = score(seen, cand)
            scored.append((max(typed, as_read), typed, as_read, read_why, cand))
        scored.sort(key=lambda s: (s[0], s[4].edition_count or 0), reverse=True)
        scored = scored[:MAX_CANDIDATES]
        verdict = judge(ollama, lookup, facts, reading, [s[4] for s in scored], by) if scored else {"choice": 0, "confidence": "low", "reason": "no candidates"}
    except (AIUnavailable, ValueError, KeyError) as exc:   # the model is down, or answered with something other than the JSON asked for
        if apply:
            with transaction.atomic():
                _keep(scan_id, model, {}, None, None, f"failed: {exc}"[:400], "failed")
        return {"scan_id": scan_id, "decision": "failed", "error": str(exc)}

    picked = scored[verdict["choice"] - 1] if verdict["choice"] else None
    accepted = bool(
        picked and verdict["confidence"] in ("high", "medium") and picked[2] >= settings.auto_accept
        and picked[1] >= settings.review_floor and not (by and picked[4].year and picked[4].year > by)
    )
    order = ([picked] if picked else []) + [s for s in scored if s is not picked]
    candidates = []
    for _, typed, as_read, read_why, cand in order:
        cand.score = round(typed, 4)
        cand.reason = f"as typed {typed:.2f}; as {model} read it {as_read:.2f} ({read_why})"
        candidates.append(cand)
    decision = "accepted" if accepted else "suggested" if picked else "none"
    if picked:
        p = picked[4]
        note = (f"{model}: #1 {p.title} — {verdict['reason']} ({verdict['confidence']}; as typed {picked[1]:.2f}, "
                f"as read {picked[2]:.2f})")
    else:
        note = f"{model}: none of the candidates is this book — {verdict['reason']}"
    result = {"scan_id": scan_id, "decision": decision, "reading": reading, "verdict": verdict,
              "candidates": [{"title": c.title, "authors": c.authors[:3], "year": c.year, "as_typed": round(t, 3), "as_read": round(r, 3)}
                             for _, t, r, _, c in order],
              "pick": {"title": picked[4].title, "authors": picked[4].authors, "year": picked[4].year,
                       "work_key": picked[4].work_key, "as_typed": round(picked[1], 3), "as_read": round(picked[2], 3)} if picked else None}
    if not apply:
        return result
    with transaction.atomic():
        row = Scan.objects.select_for_update().get(id=scan_id)
        if row.status != ScanStatus.REVIEW:   # a person resolved it while the model was thinking: theirs stands
            return {"scan_id": scan_id, "decision": "skipped", "status": row.status}
        row.candidates = [c.to_dict() for c in candidates]
        row.confidence = round(picked[0], 4) if picked else (row.confidence or 0.0)
        row.note = note[:intake.NOTE_LENGTH]
        row.save(update_fields=["candidates", "confidence", "note"])
        _keep(scan_id, model, reading, picked[4].work_key or _key(picked[4]) if picked else None,
              verdict["confidence"], verdict["reason"], decision)
        if accepted:
            result["book_id"] = intake.accept(scan_id, candidate=0, resolution="model")["book_id"]
    return result


def _keep(scan_id: int, model: str, reading: dict[str, Any], choice: str | None,
          confidence: str | None, reason: str | None, decision: str) -> None:
    """Keep a verdict and log it. Call inside the transaction that acts on it."""
    ScanRematch.objects.create(scan_id=scan_id, model=model[:100], reading=reading or {}, choice=choice, confidence=confidence,
                               reason=reason, decision=decision)
    log_event("scan.rematched", scan_id=scan_id, model=model, decision=decision, choice=choice)


def rematch(settings: Settings, lookup: Lookup, ollama: Ollama, *, scan_ids: list[int] | None = None,
            limit: int | None = None, apply: bool = True, progress: Callable[[int, int, dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Every card in review (or ``scan_ids``), one at a time; returns the tally and each result."""
    ids = scan_ids or list(Scan.objects.filter(status=ScanStatus.REVIEW).order_by("id").values_list("id", flat=True))
    if limit is not None:
        ids = ids[:limit]
    results = []
    for n, scan_id in enumerate(ids, 1):
        result = rematch_scan(settings, lookup, ollama, scan_id, apply=apply)
        results.append(result)
        if progress:
            progress(n, len(ids), result)
    tally = Counter(r["decision"] for r in results)
    return {"model": ollama.chat_model, "scans": len(ids), **{k: tally.get(k, 0) for k in ("accepted", "suggested", "none", "failed", "skipped")},
            "applied": apply, "results": results}


# ---------------------------------------------------------------- an outside reviewer's verdicts
#
# The cards neither the matcher nor a local model can settle go to a stronger reviewer (a person, or a model
# such as Claude) as a sheet; its verdicts come back as JSON lines and are applied on the same terms.

DECISIONS = ("match", "none", "unsure")


def review_sheet(mirror: Any, *, limit: int = 10) -> list[dict[str, Any]]:
    """Every card in review: what it says, the local model's reading and pick, and up to ``limit`` candidate
    works from the mirror (each with its first year, editions, and who printed it by the card's date)."""

    def describe(key: str, by: int) -> dict[str, Any] | None:
        row = mirror.work(key)
        if row is None:
            return None
        houses: Counter[str] = Counter()
        years = []
        for e in mirror.editions(key, limit=400):
            if e.year and e.year <= by:
                years.append(e.year)
                houses.update(e.publishers[:2])
        return {"work": key.split("/")[-1], "title": row["title"] + (f": {row['subtitle']}" if row["subtitle"] else ""),
                "authors": mirror.author_names(row)[:4], "first_year": mirror.first_year(key), "editions": row["edition_count"],
                "printed_by_card_date": {"editions": len(years), "earliest": min(years) if years else None,
                                         "publishers": [h for h, _ in houses.most_common(4)]}}

    sheet = []
    for row in Scan.objects.filter(status=ScanStatus.REVIEW).order_by("id"):
        scan = intake.scan_dict(row)
        by = intake.published_by_of(scan)
        facts = card_facts(scan)
        last = ScanRematch.objects.filter(scan_id=row.id).order_by("-id").first()
        reading = (last.reading or {}) if last else {}
        keys = [c["work_key"] for c in scan["candidates"] or [] if c.get("work_key")]
        title, authors = facts.get("title") or "", facts.get("authors") or []
        queries = [(title, authors[0] if authors else None), (title, None)]
        if reading.get("title"):
            queries += [(reading["title"], (reading.get("authors") or [None])[0]), (reading["title"], None)]
        for t, a in queries:
            if t:
                keys += [f"openlibrary:/works/OL{found['id']}W" for found in mirror.search_works(t, a, limit=5)]
        candidates: list[dict[str, Any]] = []
        for key in dict.fromkeys(keys):
            found = describe(key, by)
            if found:
                candidates.append(found)
            if len(candidates) == limit:
                break
        sheet.append({"scan": row.id, "printed_by": by, "card": facts, "note": scan["note"],
                      "local_model": {"reading": reading, "pick": (last.choice or "").split("/")[-1] or None,
                                      "confidence": last.confidence, "reason": last.reason} if last else None,
                      "candidates": candidates})
    return sheet


def _checked(verdicts: list[dict[str, Any]], reviewer: str, resolution: str) -> list[dict[str, Any]]:
    """The verdicts, each naming a scan that exists, before any is applied: a bad line stops nothing half-done."""
    if not reviewer.strip() or len(reviewer) > 100:
        raise intake.IntakeError("the reviewer's name must be 1 to 100 characters")
    if not resolution.strip() or len(resolution) > 40:
        raise intake.IntakeError("the resolution must be 1 to 40 characters")
    checked = []
    for n, v in enumerate(verdicts, 1):
        if not isinstance(v, dict) or not str(v.get("scan", "")).isdigit():
            raise intake.IntakeError(f"verdict {n} names no scan (it needs \"scan\": a scan id)")
        if v.get("decision") not in DECISIONS:
            raise intake.IntakeError(f"verdict {n}: decision must be one of {', '.join(DECISIONS)}")
        checked.append({**v, "scan": int(v["scan"])})
    ids = {v["scan"] for v in checked}
    missing = sorted(ids - set(Scan.objects.filter(id__in=ids).values_list("id", flat=True)))
    if missing:
        raise intake.IntakeError(f"no scan {missing[0]}" + (f" (nor {', '.join(map(str, missing[1:6]))})" if len(missing) > 1 else ""))
    return checked


def apply_verdicts(mirror: Any, verdicts: list[dict[str, Any]], *, reviewer: str, resolution: str = "reviewer",
                   apply: bool = True) -> dict[str, Any]:
    """Each verdict: {"scan", "decision": match | none | unsure, "work": "OL…W", "confidence", "reason", "book"},
    and for one volume of a set that Open Library records as one work, "separate": true and the volume's own
    "title". A match at high or medium confidence is accepted when the work is in the mirror and was in print
    by the card's date; a low one, or one not in print by then, is a suggestion. The rest stay in review, noted."""
    tally: Counter[str] = Counter()
    problems = []
    for v in _checked(verdicts, reviewer, resolution):
        scan = intake.get_scan(v["scan"])
        if scan["status"] != ScanStatus.REVIEW:
            tally["not in review"] += 1
            continue
        by = intake.published_by_of(scan)
        reason = str(v.get("reason") or "").strip()
        confidence = v.get("confidence") if v.get("confidence") in ("high", "medium", "low") else "low"
        reading = {"book": v.get("book")}
        if v.get("decision") != "match" or not v.get("work"):
            verdict = "unsure" if v.get("decision") == "unsure" else "none"
            tally[verdict] += 1
            if apply:
                note = f"{reviewer}: {verdict} — {reason}" + (f" Reads as: {v['book']}." if v.get("book") else "")
                with transaction.atomic():
                    Scan.objects.filter(id=scan["id"]).update(note=note[:intake.NOTE_LENGTH])
                    _keep(scan["id"], reviewer, reading, None, "low" if verdict == "unsure" else confidence, f"{verdict}: {reason}", "none")
            continue
        key = f"openlibrary:/works/{str(v['work']).split('/')[-1]}"
        row = mirror.work(key)
        if row is None:
            tally["unknown work"] += 1
            problems.append(f"scan {scan['id']}: {v['work']} is not in the mirror")
            continue
        first = mirror.first_year(key)
        printed = (first is not None and first <= by) or any(e.year and e.year <= by for e in mirror.editions(key, limit=500))
        if not printed:
            problems.append(f"scan {scan['id']}: {v['work']} has no edition by {by}: a suggestion only")
        accept = confidence in ("high", "medium") and printed
        tally["accepted" if accept else "suggested"] += 1
        if not apply:
            continue
        cand = mirror.candidate(row)
        cand.year = first
        obs = Observation.from_dict(scan["parsed"])
        obs.published_by = obs.published_by or by
        cand.score, _ = score(obs, cand)
        cand.reason = f"{reviewer}: {reason} ({confidence}); as typed {cand.score:.2f}"
        others = [Candidate.from_dict(c) for c in scan["candidates"] or [] if c.get("work_key") != key]
        with transaction.atomic():
            Scan.objects.filter(id=scan["id"]).update(
                candidates=[c.to_dict() for c in [cand, *others]], note=f"{reviewer}: #1 {cand.title} — {reason} ({confidence})"[:intake.NOTE_LENGTH])
            _keep(scan["id"], reviewer, reading, key, confidence, reason, "accepted" if accept else "suggested")
            if accept:
                intake.accept(scan["id"], candidate=0, resolution=resolution, separate=bool(v.get("separate")),
                              title=str(v["title"]).strip() if v.get("separate") and v.get("title") else None)
    return {"reviewer": reviewer, **{k: tally.get(k, 0) for k in ("accepted", "suggested", "none", "unsure", "unknown work", "not in review")},
            "applied": apply, "problems": problems}
