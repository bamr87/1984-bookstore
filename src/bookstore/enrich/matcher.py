"""Matching: from what a scan saw to the books it might be, each with a score and the reason for it.

The rules, learned from the 2023 pipeline that took the first search hit as the answer:

* A checksummed ISBN from a barcode or a person is the strongest evidence: its edition scores 1.0.
* An ISBN from an untrusted source (``isbn_hint``) is only a lead: its edition must also agree on
  title and author, like any other candidate.
* A title/author search finds *works*. Their ISBNs belong to many editions, so a search match never
  carries an ISBN into the catalog.
* Cards and OCR swap title and author. Each candidate is scored both ways round, and a swap costs a
  little, so the record as captured wins a tie.
* A title alone is never enough to accept without review.
* A 1978-84 inventory card's book was in print by the card's date (``Observation.published_by``): a
  work whose first edition came later is a later record of it (Open Library holds many duplicates), so
  it costs a lot, and the earlier record wins.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.records import Candidate, Observation
from ..core.text import head_similarity, name_likeness, name_similarity, similarity

if TYPE_CHECKING:   # scoring needs no database: the score alone imports without Django set up
    from .providers import Lookup

# Two unrelated titles of similar length still score ~0.5 on edit-distance ratios, and two unrelated
# names ~0.3. Below these floors a similarity is noise; above them it is stretched back to 0..1.
TITLE_FLOOR = 0.4
AUTHOR_FLOOR = 0.5
TITLE_WEIGHT = 0.6
AUTHOR_WEIGHT = 0.4
TITLE_ONLY_CAP = 0.8     # below the default auto-accept threshold on purpose
SWAP_PENALTY = 0.97
HEAD_PENALTY = 0.95      # the record's title starts with the candidate's and goes on (a subtitle, a note)
NAME_AS_TITLE_PENALTY = 0.6
HINT_BONUS = 0.05
LATER_RECORD_PENALTY = 0.6   # first published after the card's date: never accepted unseen, and an earlier record wins


def _calibrate(value: float, floor: float) -> float:
    return max(0.0, (value - floor) / (1.0 - floor))


def _title_score(observed: str, cand: Candidate) -> float:
    full = f"{cand.title}: {cand.subtitle}" if cand.subtitle else cand.title
    whole = max(similarity(observed, cand.title), similarity(observed, full))
    # either side may run on: the card adds a note, or the card has only the start of a long title
    head = max(head_similarity(observed, cand.title), head_similarity(observed, full),
               head_similarity(cand.title, observed), head_similarity(full, observed)) * HEAD_PENALTY
    return _calibrate(max(whole, head), TITLE_FLOOR)


def _author_score(observed: list[str], cand: Candidate) -> float:
    if not observed or not cand.authors:
        return 0.0
    return _calibrate(max(name_similarity(o, a) for o in observed for a in cand.authors), AUTHOR_FLOOR)


def score(obs: Observation, cand: Candidate) -> tuple[float, str]:
    """How well ``cand`` explains ``obs``, from 0 to 1, and why."""
    if obs.isbn and cand.isbn13 and obs.isbn == cand.isbn13:
        return 1.0, "isbn"
    title = (obs.title or "").strip()
    authors = [a for a in obs.authors if a.strip()]
    options: list[tuple[float, str]] = []

    def blend(t: str, a: list[str], label: str, factor: float = 1.0) -> None:
        ts = _title_score(t, cand) if t else 0.0
        as_ = _author_score(a, cand) if a else 0.0
        if t and a:
            value = TITLE_WEIGHT * ts + AUTHOR_WEIGHT * as_
            # An author who matches cannot rescue a title that does not.
            if ts < 0.5:
                value = min(value, ts + 0.15)
            options.append((value * factor, f"{label}: title {ts:.2f}, author {as_:.2f}"))
        elif t:
            options.append((min(ts * TITLE_ONLY_CAP, TITLE_ONLY_CAP) * factor, f"{label}: title {ts:.2f}, no author to confirm"))

    blend(title, authors, "as captured")
    if authors:
        # The "author" may be the title and the "title" the author (or blank).
        swapped_title = authors[0]
        swapped_authors = [title] if title else []
        # "Strachey, Lytton" read as a title matches a biography called "Lytton Strachey": a string
        # written Last, First is a name, and reading it as a title needs much stronger evidence.
        factor = SWAP_PENALTY * (NAME_AS_TITLE_PENALTY if name_likeness(swapped_title) >= 0.9 else 1.0)
        blend(swapped_title, swapped_authors, "title and author swapped", factor)
    if not options:
        return 0.0, "nothing to compare"
    value, reason = max(options)
    if obs.published_by and cand.year and cand.year > obs.published_by:
        value *= LATER_RECORD_PENALTY
        reason += f"; first published {cand.year}, after the card's {obs.published_by}: a later record, not the shop's copy"
    if obs.isbn_hint and cand.isbn13 and cand.isbn13 == obs.isbn_hint and value >= 0.5:
        value, reason = min(1.0, value + HINT_BONUS), reason + "; the recorded ISBN's edition agrees"
    return round(value, 4), reason


def find_candidates(lookup: Lookup, obs: Observation, *, limit: int = 5, good_enough: float = 0.88) -> list[Candidate]:
    """Ask the providers, score every answer, best first, one per work.

    Passes, each only when the ones before found nothing good enough: the ISBN; the recorded ISBN
    hint; title + author; the record read the other way round; free text; and last, every work by
    the author, scored on the title, for titles misread past what a search forgives
    ("Fride &prejudice." is still recognisably "Pride and Prejudice").
    """
    pool: list[Candidate] = []

    def best() -> float:
        return max((score(obs, c)[0] for c in pool), default=0.0)

    if obs.isbn:
        pool += lookup.by_isbn(obs.isbn)
        if pool:
            # A scanned ISBN that a provider knows needs no further search.
            return _rank(obs, pool, limit)
    if obs.isbn_hint:
        pool += lookup.by_isbn(obs.isbn_hint)
    title = (obs.title or "").strip()
    author = obs.authors[0] if obs.authors else ""
    if not (title or author):
        return _rank(obs, pool, limit)
    if title and author:
        pool += lookup.search(title, author, limit=limit)
    looks_swapped = bool(author) and (not title or name_likeness(title) > name_likeness(author))
    if best() < good_enough and looks_swapped:
        # The "author" is probably the title: search it as one, alone.
        pool += lookup.search(author, None, limit=limit)
    if best() < good_enough and title and not author:
        pool += lookup.search(title, None, limit=limit)
    if best() < good_enough and title and author:
        pool += lookup.general(f"{title} {author}", limit=limit)
    if best() < good_enough and author and not looks_swapped:
        pool += lookup.by_author(author)
    return _rank(obs, pool, limit)


def _rank(obs: Observation, pool: list[Candidate], limit: int) -> list[Candidate]:
    best: dict[str, Candidate] = {}
    for cand in pool:
        cand.score, cand.reason = score(obs, cand)
        key = cand.isbn13 or cand.work_key or f"{cand.title}|{','.join(cand.authors)}"
        if key not in best or cand.score > best[key].score:
            best[key] = cand
    ranked = sorted(best.values(), key=lambda c: (c.score, c.isbn13 is not None, c.edition_count or 0), reverse=True)
    return ranked[:limit]
