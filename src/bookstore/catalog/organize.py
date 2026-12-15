"""Organization: tags, collections, and shelving suggestions from a book's subjects. Shelf locations
themselves are in ``inventory.services`` (``ensure_location``, ``locations``)."""

from __future__ import annotations

import re
from typing import Any

from django.db import transaction
from django.db.models import Count
from django.db.models.functions import Lower

from ..core.audit import log_event
from ..inventory.services import OrganizeError, clean_path, location_path, move
from .models import Book, Collection, CollectionBook, Tag
from .services import reindex, subjects_of, tags_of

# Section -> words that, found in a book's subjects, place it there. First match wins, so the more
# specific sections come before the general ones. A store replaces this with its own map.
DEFAULT_SECTIONS: list[tuple[str, tuple[str, ...]]] = [
    ("Children", ("juvenile", "children", "picture book", "young adult")),
    ("Mystery & Crime", ("detective", "mystery", "crime", "thriller", "suspense")),
    ("Science Fiction & Fantasy", ("science fiction", "fantasy", "dystopia", "space opera")),
    ("Poetry", ("poetry", "poems", "verse")),
    ("Drama", ("drama", "plays", "theater", "theatre")),
    ("Biography", ("biography", "autobiography", "memoir", "correspondence", "letters")),
    ("History", ("history", "historical", "war", "military")),
    ("Philosophy", ("philosophy", "ethics", "metaphysics")),
    ("Religion", ("religion", "theology", "bible", "spirituality")),
    ("Science", ("science", "mathematics", "physics", "biology", "chemistry", "astronomy", "nature")),
    ("Art", ("art", "painting", "photography", "architecture", "design", "music")),
    ("Travel", ("travel", "description and travel", "guidebooks")),
    ("Cookery", ("cooking", "cookery", "recipes", "food")),
    ("Reference", ("dictionaries", "encyclopedias", "reference", "handbooks")),
    ("Fiction", ("fiction", "novel", "stories", "literature")),
]


def tag(book_id: int, *tags: str) -> list[str]:
    with transaction.atomic():
        have = {t.lower() for t in tags_of(book_id)}
        for raw in tags:
            value = " ".join(raw.split()).strip().lower()
            if value and value not in have:
                Tag.objects.create(book_id=book_id, tag=value)
                have.add(value)
        log_event("book.tagged", book_id=book_id, tags=list(tags))
        reindex(book_id)
    return tags_of(book_id)


def untag(book_id: int, *tags: str) -> list[str]:
    with transaction.atomic():
        for raw in tags:
            Tag.objects.filter(book_id=book_id, tag__iexact=raw.strip()).delete()
        log_event("book.untagged", book_id=book_id, tags=list(tags))
        reindex(book_id)
    return tags_of(book_id)


def all_tags() -> list[dict[str, Any]]:
    rows = Tag.objects.annotate(key=Lower("tag")).values("key").annotate(books=Count("id")).order_by("-books", "key")
    return [{"tag": r["key"], "books": r["books"]} for r in rows]


def create_collection(name: str, description: str | None = None, *, public: bool | None = None) -> dict[str, Any]:
    name = " ".join(name.split())
    if not name:
        raise OrganizeError("a collection needs a name")
    with transaction.atomic():
        found = Collection.objects.filter(name__iexact=name).first()
        if found is None:
            found = Collection.objects.create(name=name, description=description, public=True if public is None else public)
        else:
            changed = []
            if description:
                found.description = description
                changed.append("description")
            if public is not None:
                found.public = public
                changed.append("public")
            if changed:
                found.save(update_fields=changed)
    return collection(found.name)


def collection(name: str) -> dict[str, Any]:
    found = Collection.objects.filter(name__iexact=name.strip()).first()
    if found is None:
        raise OrganizeError(f"no collection {name!r}")
    books = Book.objects.filter(collection_entries__collection=found).order_by("sort_title").values("id", "title")
    return {"id": found.id, "name": found.name, "description": found.description, "public": found.public,
            "created_at": found.created_at, "books": list(books)}


def collections() -> list[dict[str, Any]]:
    rows = Collection.objects.annotate(entry_count=Count("entries")).order_by(Lower("name"))
    return [{"id": c.id, "name": c.name, "description": c.description, "public": c.public, "books": c.entry_count} for c in rows]


def add_to_collection(name: str, *book_ids: int) -> dict[str, Any]:
    coll = collection(name)
    with transaction.atomic():
        for book_id in book_ids:
            if not Book.objects.filter(id=book_id).exists():
                raise OrganizeError(f"no book {book_id}")
            CollectionBook.objects.get_or_create(collection_id=coll["id"], book_id=book_id)
    return collection(name)


def remove_from_collection(name: str, *book_ids: int) -> dict[str, Any]:
    coll = collection(name)
    CollectionBook.objects.filter(collection_id=coll["id"], book_id__in=book_ids).delete()
    return collection(name)


def suggest_section(subjects: list[str], sections: list[tuple[str, tuple[str, ...]]] | None = None) -> str | None:
    """The section whose keywords appear in the most subjects; on a tie, the earlier (more specific) one.

    Counting rather than taking the first hit keeps one stray subject ("Juvenile fiction" on a
    children's edition of Mansfield Park) from outvoting the other twenty.
    """
    lowered = [s.lower() for s in subjects if s]
    if not lowered:
        return None
    best, best_votes = None, 0
    for section, words in sections or DEFAULT_SECTIONS:
        patterns = [re.compile(rf"\b{re.escape(w)}") for w in words]
        votes = sum(1 for subject in lowered if any(p.search(subject) for p in patterns))
        if votes > best_votes:
            best, best_votes = section, votes
    return best


def shelving_plan(*, root: str = "", only_unshelved: bool = True) -> list[dict[str, Any]]:
    """Where each in-stock copy would go by subject. Nothing moves until ``apply_plan``."""
    from ..inventory.models import Copy

    query = Copy.objects.filter(status__in=("in_stock", "reserved")).select_related("book").order_by("id")
    if only_unshelved:
        query = query.filter(location__isnull=True)
    plan = []
    for copy in query:
        section = suggest_section(subjects_of(copy.book_id))
        if not section:
            continue
        target = clean_path(f"{root}/{section}" if root else section)
        current = location_path(copy.location_id)
        if (current or "").lower() != target.lower():
            plan.append({"copy_id": copy.id, "sku": copy.sku, "title": copy.book.title, "from": current, "to": target})
    return plan


def apply_plan(plan: list[dict[str, Any]]) -> int:
    with transaction.atomic():
        for step in plan:
            move(step["copy_id"], step["to"])
    return len(plan)
