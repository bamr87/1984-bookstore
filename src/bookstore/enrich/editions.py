"""From a matched work to the edition a shop actually stocked, and the book's metadata from the mirror.

A title/author match names a *work*; its ISBNs belong to many editions (see docs/intake.md). An
inventory card knows more than a title: the publisher ("Penguin"), sometimes a distributor, the
binding ("paper"), the date the shop received it, and often the publisher's catalog number ("MB22",
"SB 325", or the title digits of the ISBN itself). Those are matched against each of the work's
editions in the Open Library mirror:

* **publisher**: the card's publisher against the edition's (house words like "Books" and "Press" do
  not count), and less strongly the card's source line, which is sometimes the publisher too;
* **binding**: paper or cloth against the edition's format;
* **date**: an edition published after the shop received the book cannot be it;
* **code**: the card's catalog number in the edition's series or inside its ISBN.

The best few are kept in ``book_editions`` with their evidence. The top one is *probable* when it
agrees on the publisher and scores well clear of the next; it still is not the book's ISBN until a
person confirms it, so ``books.isbn13`` keeps the rule that an ISBN is stored only when certain.

The scoring needs nothing but the mirror; the catalog side writes through ``catalog.services`` and
``catalog.organize``, and the ranked editions go into ``catalog.BookEdition``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from django.db import transaction
from django.db.models import Case, Value, When

from ..conf import Settings, current
from ..core.audit import log_event
from ..core.errors import Unavailable
from ..core.records import CARD_YEARS
from ..core.text import fold, similarity
from .mirror import Edition, Mirror

HOUSE_WORDS = frozenset(
    "the and of press books book publishers publisher publishing pub co company inc incorporated corp ltd limited "
    "house university univ u p pr group editions edition paperbacks paperback classics library usa ny new york".split())
PAPER = ("paper", "pbk", "pb", "mass market", "trade", "softcover", "soft cover", "perfect")
CLOTH = ("hard", "cloth", "library", "board", "hb", "hc")
PROBABLE = 0.75
MARGIN = 0.1
CARD_COLLECTION = "Inventory cards 1978-1984"


@dataclass
class EditionMatch:
    edition: Edition
    score: float
    evidence: list[str] = field(default_factory=list)
    probable: bool = False


@dataclass
class CardEvidence:
    publisher: str | None = None
    source: str | None = None
    binding: str | None = None
    received_year: int | None = None
    code: str | None = None
    printed_isbns: frozenset[str] = frozenset()   # ISBNs printed in the copy (its copyright page, digits both readings agreed on)
    printed_text: str | None = None               # the copy's copyright page, for the publisher's name
    carded: bool = False                          # on a 1978-84 inventory card

    @property
    def published_by(self) -> int | None:
        """The latest year the shop's copy can have been printed: its first receipt, else 1984 for a carded
        book; no limit for one that is not."""
        return self.received_year or (CARD_YEARS[1] if self.carded else None)

    @classmethod
    def from_cards(cls, cards: list[dict[str, Any]]) -> "CardEvidence":
        ev = cls(carded=bool(cards))
        for card in cards:
            ev.publisher = ev.publisher or card.get("publisher")
            if card.get("source") and card.get("source_as_written") != "ditto":
                ev.source = ev.source or card.get("source")
            ev.binding = ev.binding or card.get("binding_normalized")
            ev.code = ev.code or card.get("code")
            # only the cards' own years: a later reorder or a misread date says nothing about the printing
            years = [y for y in (_year(r.get("date_iso")) for r in card.get("received") or []) if y and CARD_YEARS[0] <= y <= CARD_YEARS[1]]
            if years:
                ev.received_year = min([y for y in (ev.received_year,) if y] + years)
        return ev


def _year(date_iso: Any) -> int | None:
    text = str(date_iso or "")[:4]
    return int(text) if text.isdigit() else None


# How the cards' typists shortened publishers' names
PUBLISHER_SHORTHAND = {
    "hbj": "harcourt brace jovanovich", "hbw": "harcourt brace world", "rkp": "routledge kegan paul",
    "s s": "simon schuster", "ss": "simon schuster", "fsg": "farrar straus giroux", "hrw": "holt rinehart winston",
    "nal": "new american library", "ucp": "university chicago", "oup": "oxford", "cup": "cambridge", "mit": "mit",
    "lb": "little brown", "hm": "houghton mifflin", "dd": "doubleday", "ww norton": "norton", "pb": "pocket books",
}


def _house(text: str | None) -> set[str]:
    folded = fold(text)
    folded = PUBLISHER_SHORTHAND.get(folded, folded)
    return {t for t in re.findall(r"[a-z0-9]+", folded) if t not in HOUSE_WORDS and len(t) > 1}


def _covers(want: str, have: set[str]) -> bool:
    """A card's word is in the edition's publisher, whole or as a typist's abbreviation ("cal" -> "california")."""
    return want in have or (len(want) >= 3 and any(h.startswith(want) for h in have))


def publisher_match(card: str | None, publishers: list[str]) -> float:
    """1.0 when every distinctive word of the card's publisher is in one of the edition's."""
    want = _house(card)
    if not want or not publishers:
        return 0.0
    house = next((t for t in re.findall(r"[a-z0-9]+", fold(PUBLISHER_SHORTHAND.get(fold(card), card))) if t in want), None)
    best = 0.0
    for pub in publishers:
        have = _house(pub)
        if not have:
            continue
        exact = sum(_covers(w, have) for w in want) / len(want)
        if house and _covers(house, have):
            exact = max(exact, 0.85)                   # the house matches; the rest is an imprint ("Avon Bard")
        fuzzy = max(similarity(" ".join(sorted(want)), " ".join(sorted(have))) - 0.1, 0.0)
        best = max(best, exact, fuzzy)
    return min(best, 1.0)


def publisher_printed(text: str | None, publishers: list[str]) -> float:
    """How fully an edition's publisher is named in a page's text (a copyright page): 1.0 when every
    distinctive word of it is there, at least 0.85 when the house's own word is."""
    words = set(re.findall(r"[a-z0-9]+", fold(text)))
    if not words or not publishers:
        return 0.0
    best = 0.0
    for pub in publishers:
        have = _house(pub)
        if not have:
            continue
        score = sum(w in words for w in have) / len(have)
        house = next((t for t in re.findall(r"[a-z0-9]+", fold(pub)) if t in have), None)
        if house and house in words and len(house) >= 4:
            score = max(score, 0.85)
        best = max(best, score)
    return min(best, 1.0)


def binding_family(text: str | None) -> str | None:
    t = fold(text)
    if not t:
        return None
    if any(p in t for p in PAPER):
        return "paper"
    if any(c in t for c in CLOTH):
        return "cloth"
    return None


def code_match(code: str | None, edition: Edition) -> bool:
    """The card's catalog number in the edition's series ("Midland books ; MB 22") or ISBN title digits."""
    digits = re.sub(r"\D", "", code or "")
    if len(digits) < 2:
        return False
    if edition.series and digits in re.findall(r"\d+", edition.series):
        letters = re.sub(r"[^a-z]", "", fold(code))
        return not letters or letters in re.sub(r"[^a-z]", "", fold(edition.series)) or len(digits) >= 3
    if len(digits) >= 4:
        for isbn in [edition.isbn10 or ""] + [i[3:12] for i in edition.isbns]:
            if digits in isbn[:9]:
                return True
    return False


def score_edition(ev: CardEvidence, edition: Edition) -> EditionMatch:
    evidence: list[str] = []
    pub = publisher_match(ev.publisher, edition.publishers)
    src = publisher_match(ev.source, edition.publishers) * 0.7 if ev.source else 0.0
    if pub >= 0.8:
        evidence.append(f"publisher {', '.join(edition.publishers)} matches the card's {ev.publisher}")
    elif src >= 0.56:
        evidence.append(f"publisher {', '.join(edition.publishers)} matches the card's source {ev.source}")
    printed = publisher_printed(ev.printed_text, edition.publishers) if ev.printed_text else 0.0
    if printed >= 0.8 and pub < 0.8 and src < 0.56:
        evidence.append(f"publisher {', '.join(edition.publishers)} is named on the copy's copyright page")
    value = 0.45 * max(pub, src, printed)

    fam, want = binding_family(edition.physical_format), binding_family(ev.binding)
    if want and fam:
        value += 0.15 if fam == want else 0.0
        evidence.append(f"{edition.physical_format} {'matches' if fam == want else 'differs from'} the card's {ev.binding}")
    else:
        value += 0.07

    by = ev.published_by
    if edition.year and ev.received_year:
        if edition.year <= ev.received_year:
            # the printing in print when the shop bought it is the likeliest: a tie-breaking edge to recent ones
            value += 0.2 + 0.01 * (1 - min(ev.received_year - edition.year, 25) / 25)
            evidence.append(f"published {edition.year}, before the shop received it in {ev.received_year}")
        else:
            evidence.append(f"published {edition.year}, after the shop received it in {ev.received_year}: not this one")
            value *= 0.3
    elif edition.year and by:
        if edition.year <= by:
            value += 0.12
            evidence.append(f"published {edition.year}, by {by}, when the cards end")
        else:
            evidence.append(f"published {edition.year}, after the cards end in {by}: not this one")
            value *= 0.3
    else:
        value += 0.08

    if ev.code and code_match(ev.code, edition):
        value += 0.2
        evidence.append(f"the card's code {ev.code} is in its " + ("series" if edition.series and re.sub(r"\D", "", ev.code) in (edition.series or "") else "ISBN"))
    in_copy = sorted(ev.printed_isbns & {i for i in (edition.isbn13, *edition.isbns) if i})
    if in_copy:
        value += 0.5
        evidence.append(f"ISBN {in_copy[0]} is printed in the copy")
    if edition.isbn13:
        value += 0.05
    return EditionMatch(edition, round(min(value, 1.0), 3), evidence)


def _printing(e: Edition) -> tuple:
    """What makes two records the same printing when one of them lacks an ISBN: publisher and year."""
    return (" ".join(sorted(_house(", ".join(e.publishers)))), e.year)


def rank_editions(mirror: Mirror, work_keys: str | list[str], ev: CardEvidence, *, limit: int = 3) -> list[EditionMatch]:
    """The editions of a work (and of its duplicate records, given several keys) ranked by the card's evidence.

    Open Library often holds one printing twice, once without its ISBN: a record without an ISBN folds
    into one with the same publisher and year. The best is *probable* when it agrees on the publisher,
    scores at least 0.75 and leads every other printing by 0.1; an ISBN is not needed for that, since
    the edition still names the publisher, year and pages. An ISBN printed in the copy counts as much
    as the publisher does, and two printed ISBNs (cloth and paper) still need the margin to choose.
    For a carded book only the editions printed by the card's date are ranked (see ``CardEvidence``).
    """
    keys = [work_keys] if isinstance(work_keys, str) else work_keys
    by = ev.published_by
    # A carded book's copy was printed by the card's date: a later edition is not a candidate, unless its
    # ISBN is printed in the copy itself.
    editions = [e for key in keys for e in mirror.editions(key)
                if not (by and e.year and e.year > by) or ev.printed_isbns & {i for i in (e.isbn13, *e.isbns) if i}]
    matches = sorted((score_edition(ev, e) for e in editions),
                     key=lambda m: (m.score, m.edition.isbn13 is not None, -(m.edition.year or 9999)), reverse=True)
    with_isbn = {_printing(m.edition) for m in matches if m.edition.isbn13}
    out: list[EditionMatch] = []
    seen: set[Any] = set()
    for m in matches:
        if m.edition.isbn13 is None and _printing(m.edition) in with_isbn:
            continue                                   # the same printing, recorded again without its ISBN
        ident = m.edition.isbn13 or _printing(m.edition)
        if ident in seen:
            continue
        seen.add(ident)
        out.append(m)
        if len(out) == limit:
            break
    if out:
        top = out[0]
        runner = out[1].score if len(out) > 1 else 0.0
        top.probable = (top.score >= PROBABLE and top.score - runner >= MARGIN
                        and any(e.startswith(("publisher", "ISBN")) for e in top.evidence))
    return out


def sibling_works(mirror: Mirror, work_key: str, *, limit: int = 4) -> list[str]:
    """Other records of the same work: Open Library holds many duplicates, and a card's edition may sit
    under one of them. Same title (0.9 similar or better) and a shared author."""
    work = mirror.work(work_key)
    if work is None:
        return []
    authors = mirror.author_names(work)
    found = []
    for row in mirror.search_works(work["title"], authors[0] if authors else None, limit=12):
        key = f"openlibrary:/works/OL{row['id']}W"
        if key == work_key or similarity(row["title"], work["title"]) < 0.9:
            continue
        if authors and not set(mirror.author_names(row)) & set(authors):
            continue
        found.append(key)
        if len(found) == limit:
            break
    return found


# ---------------------------------------------------------------- the catalog side

def cards_for_book(book_id: int) -> list[dict[str, Any]]:
    """The inventory cards accepted onto a book (each card's fields, as digitized), oldest scan first."""
    from ..intake.models import Scan, ScanStatus

    raws = Scan.objects.filter(book_id=book_id, source="card", status=ScanStatus.ACCEPTED).order_by("id").values_list("raw", flat=True)
    return [raw["card"] for raw in raws if isinstance(raw, dict) and isinstance(raw.get("card"), dict)]


EDITION_COLUMNS = ("id", "book_id", "edition_key", "rank", "score", "probable", "confirmed", "isbn13", "isbn10", "title", "publisher",
                   "published_year", "physical_format", "pages", "series", "lc_class", "dewey", "cover_url", "evidence", "resolved_at")


def editions_of(book_id: int) -> list[dict[str, Any]]:
    """The editions a book's evidence points to, best first, each with its evidence and its Open Library id."""
    from ..catalog.models import BookEdition

    out = []
    for item in BookEdition.objects.filter(book_id=book_id).order_by("rank", "id").values(*EDITION_COLUMNS):
        item["evidence"] = item["evidence"] or []
        item["edition_id"] = item["edition_key"].rsplit("/", 1)[-1]
        out.append(item)
    return out


def _section_tags(cards: list[dict[str, Any]]) -> list[str]:
    tags = []
    for card in cards:
        for part in re.split(r"\s*/\s*", card.get("section") or ""):
            part = part.strip().rstrip(".").strip()
            if part and len(part) <= 40 and part not in tags:
                tags.append(part)
    return tags


def enrich_book(mirror: Mirror, book_id: int, *, editions: bool = True) -> dict[str, Any]:
    """Fill a book's gaps from its Open Library work, rank its editions against its cards, tag its
    card sections. Returns what changed."""
    from ..catalog import organize
    from ..catalog import services as catalog
    from ..catalog.models import BookEdition
    from ..library import services as library

    book = catalog.get_book(book_id)
    if book is None:
        raise catalog.CatalogError(f"no book {book_id}")
    changed: dict[str, Any] = {"book_id": book_id}
    work = mirror.work(book["work_key"]) if (book.get("work_key") or "").startswith("openlibrary:/works/") else None
    cards = cards_for_book(book_id)
    printed_isbns, printed_text = library.evidence(book_id)
    by = CardEvidence.from_cards(cards).published_by   # a carded book was printed by then
    gaps: dict[str, Any] = {}
    first = mirror.first_year(book["work_key"]) if work is not None else None   # read past Open Library's junk dates
    if work is not None:
        for column, value in (("description", work["description"]), ("published_year", first),
                              ("cover_url", f"https://covers.openlibrary.org/b/id/{work['cover_id']}-M.jpg" if work["cover_id"] else None)):
            if column == "published_year" and by and value and value > by:
                continue                                   # a later record's year: not the shop's copy's
            if value and not book.get(column):
                gaps[column] = value
        subjects = json.loads(work["subjects"]) if work["subjects"] else []
        if subjects and not book["subjects"]:
            gaps["subjects"] = subjects[:25]
    ranked: list[EditionMatch] = []
    records = [book["work_key"], *sibling_works(mirror, book["work_key"])] if work is not None else []
    if editions and work is not None and (cards or printed_isbns or printed_text):
        ev = CardEvidence.from_cards(cards)
        ev.printed_isbns, ev.printed_text = frozenset(printed_isbns), printed_text or None
        ranked = rank_editions(mirror, records, ev)
        top = ranked[0] if ranked and ranked[0].probable else None
        if top is not None:
            ed = top.edition
            for column, value in (("publisher", ", ".join(ed.publishers) or None), ("pages", ed.pages),
                                  ("cover_url", ed.cover_url)):
                if value and not book.get(column) and column not in gaps:
                    gaps[column] = value
    if not book.get("publisher") and "publisher" not in gaps and cards and cards[0].get("publisher"):
        gaps["publisher"] = cards[0]["publisher"]
    era = _earlier_record(mirror, book, ranked, by) if editions and work is not None and by else {}
    if work is not None and "published_year" not in era and "published_year" not in gaps:
        # a year copied from the record, when the record's year was junk ("1800" for Middlemarch): put it right
        copied = book.get("published_year") is not None and book.get("published_year") == work["first_publish_year"]
        if copied and first != book["published_year"] and not (by and first and first > by):
            era["published_year"] = first
    # how often the work was printed, across Open Library's duplicate records of it: a sign of how rare a copy is
    editions_known = 0
    for key in records:
        row = mirror.work(key)
        editions_known += (row["edition_count"] or 0) if row is not None else 0
    counted = {"edition_count": editions_known} if records and editions_known != book.get("edition_count") else {}
    with transaction.atomic():
        if gaps or era or counted:
            catalog.update_book(book_id, **{**gaps, **era, **counted})
            changed["filled"] = sorted(gaps)
        if era:
            changed["era"] = era
        if ranked:
            confirmed = set(BookEdition.objects.filter(book_id=book_id, confirmed=True).values_list("edition_key", flat=True))
            BookEdition.objects.filter(book_id=book_id, confirmed=False).delete()
            BookEdition.objects.bulk_create([
                BookEdition(book_id=book_id, edition_key=m.edition.key, rank=rank, score=m.score, probable=m.probable,
                            isbn13=m.edition.isbn13, isbn10=m.edition.isbn10, title=m.edition.title,
                            publisher=", ".join(m.edition.publishers) or None, published_year=m.edition.year,
                            physical_format=m.edition.physical_format, pages=m.edition.pages, series=m.edition.series,
                            lc_class=m.edition.lc_class, dewey=m.edition.dewey, cover_url=m.edition.cover_url, evidence=m.evidence)
                for rank, m in enumerate(ranked) if m.edition.key not in confirmed
            ])
            changed["editions"] = len(ranked)
            changed["probable_edition"] = ranked[0].edition.key if ranked[0].probable else None
            changed["probable_isbn"] = ranked[0].edition.isbn13 if ranked[0].probable else None
        tags = _section_tags(cards)
        if tags:
            organize.tag(book_id, *tags)
            changed["tags"] = tags
        if gaps or ranked or tags or era:
            log_event("book.enriched", book_id=book_id, source="openlibrary-mirror",
                      filled=changed.get("filled"), probable_isbn=changed.get("probable_isbn"), era=era or None)
        if cards:
            _join_card_collection(book_id)
    return changed


def rerank(book_id: int, settings: Settings | None = None) -> dict[str, Any] | None:
    """Rank a book's editions again from its evidence (a copyright page just arrived, say), when the shop has the
    Open Library mirror; None without one. Returns what ``enrich_book`` changed."""
    shop = settings or current()
    if shop.openlibrary_mirror is None:
        return None
    try:
        mirror = Mirror(shop.openlibrary_mirror)
    except FileNotFoundError as exc:
        raise Unavailable(f"BOOKSTORE_OPENLIBRARY_MIRROR names no mirror file: {shop.openlibrary_mirror}", code="mirror.unavailable") from exc
    try:
        return enrich_book(mirror, book_id)
    finally:
        mirror.close()


def _earlier_record(mirror: Mirror, book: dict[str, Any], ranked: list[EditionMatch], by: int) -> dict[str, Any]:
    """A carded book whose work record starts after the card's date sits on a later duplicate of the work
    (its first edition is later than the shop's copy can be). Move it to the earlier record its card's
    editions were found under, with that record's year; with none, the year is not known."""
    year = book.get("published_year")
    if not (year and year > by):
        return {}
    for m in ranked:
        key = m.edition.work_key
        if key and key != book.get("work_key"):
            year = mirror.first_year(key)
            if year and year <= by:
                return {"work_key": key, "published_year": year}
    years = [m.edition.year for m in ranked if m.edition.year]
    return {"published_year": min(years) if years else None}


def _join_card_collection(book_id: int) -> None:
    """Put a carded book in the cards' collection, making the collection the first time."""
    from ..catalog import organize
    from ..catalog.models import Collection, CollectionBook

    if CollectionBook.objects.filter(collection__name__iexact=CARD_COLLECTION, book_id=book_id).exists():
        return
    if not Collection.objects.filter(name__iexact=CARD_COLLECTION).exists():
        organize.create_collection(CARD_COLLECTION, "Books from the shop's typewritten inventory cards, digitized from the 2023 scans.")
    organize.add_to_collection(CARD_COLLECTION, book_id)


def confirm_edition(book_id: int, edition_id: str) -> dict[str, Any]:
    """A person says this is the edition: it becomes the book's ISBN, publisher, year and pages."""
    from ..catalog import services as catalog
    from ..catalog.models import BookEdition

    key = f"openlibrary:/books/{edition_id}"
    with transaction.atomic():
        row = BookEdition.objects.select_for_update().filter(book_id=book_id, edition_key=key).first()
        if row is None:
            raise catalog.CatalogError(f"book {book_id} has no edition {edition_id}")
        fields = {k: v for k, v in (("isbn13", row.isbn13), ("publisher", row.publisher), ("published_year", row.published_year),
                                    ("pages", row.pages), ("cover_url", row.cover_url)) if v}
        catalog.update_book(book_id, verified=True, **fields)
        BookEdition.objects.filter(book_id=book_id).update(confirmed=Case(When(edition_key=key, then=Value(True)), default=Value(False)))
        log_event("book.edition_confirmed", book_id=book_id, edition=key, isbn13=row.isbn13)
    return catalog.get_book(book_id) or {}


def enrich_all(mirror: Mirror, *, only_cards: bool = False, limit: int | None = None,
               progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, int]:
    from ..catalog.models import Book
    from ..intake.models import Scan, ScanStatus

    query = Book.objects.order_by("id")
    if only_cards:
        query = query.filter(id__in=Scan.objects.filter(source="card", status=ScanStatus.ACCEPTED).values("book_id"))
    ids = list(query.values_list("id", flat=True)[:limit] if limit else query.values_list("id", flat=True))
    tally = {"books": 0, "filled": 0, "with_editions": 0, "probable_edition": 0, "probable_isbn": 0, "earlier_record": 0, "year_corrected": 0}
    for book_id in ids:
        changed = enrich_book(mirror, book_id)
        tally["books"] += 1
        tally["filled"] += bool(changed.get("filled"))
        tally["with_editions"] += bool(changed.get("editions"))
        tally["probable_edition"] += bool(changed.get("probable_edition"))
        tally["probable_isbn"] += bool(changed.get("probable_isbn"))
        tally["earlier_record"] += "work_key" in (changed.get("era") or {})
        tally["year_corrected"] += "published_year" in (changed.get("era") or {})
        if progress:
            progress(changed)
    return tally
