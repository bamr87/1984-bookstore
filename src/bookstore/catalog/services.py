"""The catalog: one row per book (an edition when its ISBN is known, else a work), its authors, subjects
and tags, the search index, and the duplicate finder.

Every function returns plain dicts (the shape the API, the CLI and the MCP server have always had) and
writes an audit event for each change, inside the change's transaction.
"""

from __future__ import annotations

from typing import Any, Iterable

from django.db import connection, transaction
from django.db.models import Count, Prefetch
from django.utils import timezone

from ..core import isbn as isbnlib
from ..core.audit import log_event
from ..core.errors import DomainError
from ..core.text import clean_title, fold, person_name, sort_name, sort_title
from .models import Author, Book, BookAuthor, BookSubject, Collection, CollectionBook, Subject, Tag

EDITABLE = (
    "title", "subtitle", "publisher", "published_year", "pages", "language", "binding",
    "description", "cover_url", "work_key", "isbn13", "isbn10", "verified", "edition_count",
)
BOOK_COLUMNS = (
    "id", "isbn13", "isbn10", "title", "subtitle", "sort_title", "publisher", "published_year", "pages", "language", "binding",
    "description", "cover_url", "work_key", "source", "confidence", "verified", "edition_count", "created_at", "updated_at",
)
STOCK_STATUSES = ("in_stock", "reserved", "sold", "withdrawn")
SEARCH_CONFIG = "english"   # the text search configuration the index is built with; queries must use the same


class CatalogError(DomainError):
    """A catalog rule was broken (a duplicate ISBN, a missing title, a book still in stock)."""


# -- reading ---------------------------------------------------------------------------------------
def _books_query():
    return Book.objects.prefetch_related(
        Prefetch("book_authors", queryset=BookAuthor.objects.select_related("author").order_by("position")),
        Prefetch("book_subjects", queryset=BookSubject.objects.select_related("subject")),
        "tags",
        Prefetch("collection_entries", queryset=CollectionBook.objects.select_related("collection")),
    )


def _stock(ids: list[int]) -> dict[int, dict[str, int]]:
    from ..inventory.models import Copy

    counts: dict[int, dict[str, int]] = {i: dict.fromkeys(STOCK_STATUSES, 0) for i in ids}
    for row in Copy.objects.filter(book_id__in=ids).values("book_id", "status").annotate(n=Count("id")):
        counts[row["book_id"]][row["status"]] = row["n"]
    return counts


def book_dict(book: Book, stock: dict[str, int] | None = None) -> dict[str, Any]:
    data = {column: getattr(book, column) for column in BOOK_COLUMNS}
    data["authors"] = [ba.author.name for ba in book.book_authors.all()]
    data["subjects"] = sorted((bs.subject.name for bs in book.book_subjects.all()), key=str.lower)
    data["tags"] = sorted((t.tag for t in book.tags.all()), key=str.lower)
    data["collections"] = sorted((e.collection.name for e in book.collection_entries.all()), key=str.lower)
    data["stock"] = stock if stock is not None else _stock([book.id])[book.id]
    return data


def get_books(ids: Iterable[int]) -> list[dict[str, Any]]:
    """Books by id, in the order given, each with its authors, subjects, tags, collections and stock."""
    ids = [int(i) for i in ids]
    if not ids:
        return []
    found = {b.id: b for b in _books_query().filter(id__in=ids)}
    stock = _stock(list(found))
    return [book_dict(found[i], stock[i]) for i in ids if i in found]


def get_book(book_id: int) -> dict[str, Any] | None:
    books = get_books([book_id])
    return books[0] if books else None


def list_books(*, after_id: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    ids = list(Book.objects.filter(id__gt=after_id).order_by("id").values_list("id", flat=True)[:limit])
    return get_books(ids)


def authors_of(book_id: int) -> list[str]:
    return list(BookAuthor.objects.filter(book_id=book_id).order_by("position").values_list("author__name", flat=True))


def subjects_of(book_id: int) -> list[str]:
    return sorted(BookSubject.objects.filter(book_id=book_id).values_list("subject__name", flat=True), key=str.lower)


def tags_of(book_id: int) -> list[str]:
    return sorted(Tag.objects.filter(book_id=book_id).values_list("tag", flat=True), key=str.lower)


# -- writing ---------------------------------------------------------------------------------------
def add_book(
    *,
    title: str,
    authors: Iterable[str] = (),
    isbn: str | None = None,
    subtitle: str | None = None,
    publisher: str | None = None,
    published_year: int | None = None,
    pages: int | None = None,
    language: str | None = None,
    binding: str | None = None,
    description: str | None = None,
    cover_url: str | None = None,
    work_key: str | None = None,
    subjects: Iterable[str] = (),
    source: str = "manual",
    confidence: float | None = None,
    verified: bool = False,
    edition_count: int | None = None,
) -> int:
    title = clean_title(title)
    if not title:
        raise CatalogError("a book needs a title")
    isbn13 = None
    if isbn:
        isbn13 = isbnlib.normalize(isbn)
        if not isbn13:
            raise CatalogError(f"not a valid ISBN: {isbn}")
        existing = Book.objects.filter(isbn13=isbn13).values_list("id", flat=True).first()
        if existing:
            raise CatalogError(f"ISBN {isbn13} is already book {existing}")
    with transaction.atomic():
        book = Book.objects.create(
            isbn13=isbn13, isbn10=isbnlib.to_isbn10(isbn13) if isbn13 else None, title=title, subtitle=subtitle or None,
            sort_title=sort_title(title), publisher=publisher or None, published_year=published_year, pages=pages,
            language=language, binding=binding, description=description, cover_url=cover_url, work_key=work_key,
            source=source, confidence=confidence, verified=bool(verified), edition_count=edition_count,
        )
        set_authors(book.id, authors)
        set_subjects(book.id, subjects)
        log_event("book.added", book_id=book.id, source=source, isbn=isbn13, title=title)
        reindex(book.id)
    return book.id


def find_existing(*, isbn13: str | None = None, work_key: str | None = None, title: str | None = None,
                  authors: Iterable[str] = ()) -> int | None:
    """The book a new record would duplicate: same ISBN, else same work, else same title and first author."""
    if isbn13:
        found = Book.objects.filter(isbn13=isbn13).values_list("id", flat=True).first()
        if found:
            return found
    if work_key:
        # Without an ISBN on the new record, the work stands for the book; with one, only an ISBN-less row
        # of the same work is the same book (another edition is a different one).
        query = Book.objects.filter(work_key=work_key)
        if isbn13:
            query = query.filter(isbn13__isnull=True)
        found = query.order_by("id").values_list("id", flat=True).first()
        if found:
            return found
    if title and not isbn13:
        key = sort_title(title)
        first = fold(person_name(next(iter(authors), "")))
        for book_id in Book.objects.filter(sort_title=key, isbn13__isnull=True).order_by("id").values_list("id", flat=True):
            names = [fold(a) for a in authors_of(book_id)]
            if not first or not names or first in names:
                return book_id
    return None


def upsert_from_candidate(cand, *, binding: str | None = None, separate: bool = False) -> tuple[int, bool]:
    """Catalog a provider's match (a ``Candidate``): fill gaps in an existing book, or add it. Returns
    ``(book_id, created)``.

    ``separate`` keeps the match off another book of the same work: one volume of a set that Open Library
    records once is a book of its own. It still joins a book with the same title and author (the same volume).
    """
    isbn13 = isbnlib.normalize(cand.isbn13) if cand.isbn13 else None
    book_id = find_existing(isbn13=isbn13, work_key=None if separate else cand.work_key, title=cand.title, authors=cand.authors)
    if book_id is None:
        return add_book(
            title=cand.title, authors=cand.authors, isbn=isbn13, subtitle=cand.subtitle, publisher=cand.publisher,
            published_year=cand.year, pages=cand.pages, language=cand.language, binding=binding,
            description=cand.description, cover_url=cand.cover_url, work_key=cand.work_key, subjects=cand.subjects,
            source=cand.provider, confidence=round(cand.score, 3), verified=True, edition_count=cand.edition_count,
        ), True
    book = get_book(book_id)
    assert book is not None
    gaps: dict[str, Any] = {}
    for column, value in (
        ("subtitle", cand.subtitle), ("publisher", cand.publisher), ("published_year", cand.year), ("pages", cand.pages),
        ("language", cand.language), ("description", cand.description), ("cover_url", cand.cover_url),
        ("work_key", cand.work_key), ("binding", binding), ("isbn13", isbn13), ("edition_count", cand.edition_count),
    ):
        if value and not book.get(column):
            gaps[column] = value
    if gaps:
        update_book(book_id, **gaps)
    if (cand.subjects and not book["subjects"]) or (cand.authors and not book["authors"]):
        with transaction.atomic():
            if cand.subjects and not book["subjects"]:
                set_subjects(book_id, cand.subjects)
            if cand.authors and not book["authors"]:
                set_authors(book_id, cand.authors)
            reindex(book_id)
    return book_id, False


def update_book(book_id: int, **fields: Any) -> dict[str, Any]:
    unknown = set(fields) - set(EDITABLE) - {"authors", "subjects"}
    if unknown:
        raise CatalogError(f"cannot edit: {', '.join(sorted(unknown))}")
    if not Book.objects.filter(id=book_id).exists():
        raise CatalogError(f"no book {book_id}")
    authors = fields.pop("authors", None)
    subjects = fields.pop("subjects", None)
    if "isbn13" in fields and fields["isbn13"]:
        isbn13 = isbnlib.normalize(fields["isbn13"])
        if not isbn13:
            raise CatalogError(f"not a valid ISBN: {fields['isbn13']}")
        clash = Book.objects.filter(isbn13=isbn13).exclude(id=book_id).values_list("id", flat=True).first()
        if clash:
            raise CatalogError(f"ISBN {isbn13} is already book {clash}")
        fields["isbn13"], fields["isbn10"] = isbn13, isbnlib.to_isbn10(isbn13)
    if "title" in fields:
        fields["title"] = clean_title(fields["title"] or "")
        if not fields["title"]:
            raise CatalogError("a book needs a title")
        fields["sort_title"] = sort_title(fields["title"])
    if "verified" in fields:
        fields["verified"] = bool(fields["verified"])
    with transaction.atomic():
        Book.objects.filter(id=book_id).update(**fields, updated_at=timezone.now())
        if authors is not None:
            set_authors(book_id, authors)
        if subjects is not None:
            set_subjects(book_id, subjects)
        changed = sorted(fields) + (["authors"] if authors is not None else []) + (["subjects"] if subjects is not None else [])
        log_event("book.updated", book_id=book_id, fields=changed)
        reindex(book_id)
    book = get_book(book_id)
    assert book is not None
    return book


def delete_book(book_id: int) -> None:
    from ..inventory.models import Copy

    if Copy.objects.filter(book_id=book_id).exists():
        raise CatalogError(f"book {book_id} has copies; withdraw or merge them first")
    with transaction.atomic():
        Book.objects.filter(id=book_id).delete()
        log_event("book.deleted", book_id=book_id)


def set_authors(book_id: int, names: Iterable[str]) -> None:
    BookAuthor.objects.filter(book_id=book_id).delete()
    seen: set[str] = set()
    for position, raw in enumerate(names):
        name = person_name(raw)
        if not name or fold(name) in seen:
            continue
        seen.add(fold(name))
        author = Author.objects.filter(name__iexact=name).first() or Author.objects.create(name=name, sort_name=sort_name(name))
        BookAuthor.objects.get_or_create(book_id=book_id, author=author, defaults={"position": position})


def set_subjects(book_id: int, names: Iterable[str]) -> None:
    BookSubject.objects.filter(book_id=book_id).delete()
    seen: set[str] = set()
    for raw in list(names)[:40]:
        name = " ".join(str(raw).split()).strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        subject = Subject.objects.filter(name__iexact=name).first() or Subject.objects.create(name=name)
        BookSubject.objects.get_or_create(book_id=book_id, subject=subject)


# -- the search index ------------------------------------------------------------------------------
_REINDEX_SQL = f"""
UPDATE books b SET search_vector =
    setweight(to_tsvector('{SEARCH_CONFIG}', unaccent(coalesce(b.title, '') || ' ' || coalesce(
        (SELECT string_agg(a.name, ' ') FROM book_authors ba JOIN authors a ON a.id = ba.author_id WHERE ba.book_id = b.id), ''))), 'A')
 || setweight(to_tsvector('simple', coalesce(b.isbn13, '') || ' ' || coalesce(b.isbn10, '')), 'A')
 || setweight(to_tsvector('{SEARCH_CONFIG}', unaccent(coalesce(b.subtitle, ''))), 'B')
 || setweight(to_tsvector('{SEARCH_CONFIG}', unaccent(
        coalesce((SELECT string_agg(s.name, ' ') FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id WHERE bs.book_id = b.id), '')
        || ' ' || coalesce((SELECT string_agg(t.tag, ' ') FROM tags t WHERE t.book_id = b.id), '')
        || ' ' || coalesce(b.publisher, ''))), 'C')
 || setweight(to_tsvector('{SEARCH_CONFIG}', unaccent(coalesce(b.description, ''))), 'D')
"""


def reindex(book_id: int) -> None:
    """Rewrite one book's search vector from it, its authors, subjects, tags and ISBNs."""
    with connection.cursor() as cur:
        cur.execute(_REINDEX_SQL + " WHERE b.id = %s", [book_id])


def reindex_all() -> int:
    with connection.cursor() as cur:
        cur.execute(_REINDEX_SQL)
        return cur.rowcount


# -- duplicates and merging ------------------------------------------------------------------------
def duplicates() -> list[list[dict[str, Any]]]:
    """Groups of books that are probably the same: one work, or one title by one first author."""
    firsts = dict(BookAuthor.objects.filter(position=0).values_list("book_id", "author__name"))
    groups: dict[tuple[str, str], list[int]] = {}
    for book_id, work_key, key in Book.objects.order_by("id").values_list("id", "work_key", "sort_title"):
        keys = [("title", f"{key}|{fold(firsts.get(book_id, ''))}")]
        if work_key:
            keys.append(("work", work_key))
        for k in keys:
            groups.setdefault(k, []).append(book_id)
    seen: set[tuple[int, ...]] = set()
    out = []
    for ids in groups.values():
        unique = tuple(sorted(set(ids)))
        if len(unique) > 1 and unique not in seen:
            seen.add(unique)
            out.append(get_books(unique))
    return out


def merge_books(keep_id: int, drop_id: int) -> dict[str, Any]:
    """Fold ``drop_id`` into ``keep_id``: copies, order lines, scans, text from inside the book, market prices
    found by its title, tags and collections move; empty fields fill."""
    from ..intake.models import Scan
    from ..inventory.models import Copy
    from ..library.models import BookText
    from ..market.models import MarketQuote
    from ..sales.models import OrderLine

    if keep_id == drop_id:
        raise CatalogError("cannot merge a book into itself")
    keep, drop = get_book(keep_id), get_book(drop_id)
    if keep is None or drop is None:
        raise CatalogError("both books must exist")
    with transaction.atomic():
        for model in (Copy, OrderLine, Scan, BookText, MarketQuote):
            model.objects.filter(book_id=drop_id).update(book_id=keep_id)
        kept_tags = {t.lower() for t in keep["tags"]}
        for tag in Tag.objects.filter(book_id=drop_id):
            if tag.tag.lower() not in kept_tags:
                Tag.objects.create(book_id=keep_id, tag=tag.tag)
        kept_collections = set(CollectionBook.objects.filter(book_id=keep_id).values_list("collection_id", flat=True))
        for entry in CollectionBook.objects.filter(book_id=drop_id).exclude(collection_id__in=kept_collections):
            CollectionBook.objects.create(collection_id=entry.collection_id, book_id=keep_id, added_at=entry.added_at)
        fills = {c: drop[c] for c in ("subtitle", "publisher", "published_year", "pages", "language", "binding", "description",
                                      "cover_url", "work_key", "edition_count") if drop.get(c) and not keep.get(c)}
        isbn_moves = not keep["isbn13"] and drop["isbn13"]
        Book.objects.filter(id=drop_id).delete()
        if isbn_moves:
            fills["isbn13"] = drop["isbn13"]
        if fills:
            update_book(keep_id, **fills)
        if not keep["authors"] and drop["authors"]:
            set_authors(keep_id, drop["authors"])
        if not keep["subjects"] and drop["subjects"]:
            set_subjects(keep_id, drop["subjects"])
        log_event("book.merged", book_id=keep_id, merged=drop_id)
        reindex(keep_id)
    merged = get_book(keep_id)
    assert merged is not None
    return merged


def collections_named(names: Iterable[str]) -> list[Collection]:
    lowered = [n.lower() for n in names]
    return [c for c in Collection.objects.all() if c.name.lower() in lowered]
