"""What the public sees of the catalog: the reads behind the storefront's pages.

The whole library is public: every catalogued book has a page, in stock or not. What stays inside is the
shop's own business: market values and their history, costs, shelf locations, private collections, the
staff's notes and the review queue. Each function here returns only public fields, picked by name, so a
field added to a service later does not leak onto a page.

Text from inside the books is public as snippets only (the publishers own it): at most ``SNIPPETS_PER_BOOK``
fragments of at most ``SNIPPET_WORDS`` words from a book, and never most of a short page.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from django.contrib.postgres.search import SearchHeadline, SearchQuery, SearchRank
from django.core.cache import cache
from django.db.models import Count, Exists, F, Max, OuterRef, Q, Window
from django.db.models.functions import Lower, RowNumber
from django.utils.text import slugify

from ..catalog import search
from ..catalog.models import Author, Book, BookAuthor, BookEdition, BookEmbedding, BookSubject, Collection, Subject, Tag
from ..conf import current
from ..enrich.covers import Localizer
from ..inventory.models import Condition, Copy, Status
from ..library import services as booktext
from ..library.models import BookPage, BookText
from ..market.models import BookRarity

PER_PAGE = 24
MAX_PAGE = 200                 # deep pages of a listing are for crawlers; the sitemap serves them better
PUBLIC_SORTS = ("relevance", "title", "author", "year", "publisher", "added", "rarity")   # never market value
INSIDE_BOOKS_PER_PAGE = 20
INSIDE_MAX_PAGE = 10
SNIPPETS_PER_BOOK = 3
SNIPPET_WORDS = 30
QUERY_MAX = 200
CONDITIONS = dict(Condition.choices)
_MARKED = re.compile(f"{booktext.SNIPPET_OPEN}(.*?){booktext.SNIPPET_CLOSE}", re.S)


def slug(text: str | None, fallback: str = "book") -> str:
    return slugify(text or "")[:80].strip("-") or fallback


def covered(url: str | None) -> str | None:
    """A cover's URL, served from the shop's own folder when it has the file."""
    return Localizer(current().covers_dir)(url) if url else None


def listing(item: dict[str, Any]) -> dict[str, Any]:
    """A book as a listing shows it in public: from ``catalog.search.summaries``, by name, without values."""
    return {
        "id": item["id"], "title": item["title"], "subtitle": item.get("subtitle"), "authors": item.get("authors") or [],
        "published_year": item.get("published_year"), "publisher": item.get("publisher"), "binding": item.get("binding"),
        "cover": covered(item.get("cover_url")), "in_stock": item.get("in_stock") or 0, "price_from": item.get("price_from"),
        "rarity": item.get("rarity"), "slug": slug(item["title"]),
    }


def listings(book_ids: list[int]) -> list[dict[str, Any]]:
    return [listing(item) for item in search.summaries(book_ids)]


# ---------------------------------------------------------------- browse and search

def _int(value: Any, low: int, high: int) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def public_query(params: dict[str, str], *, page: int = 1) -> search.Query:
    """A catalog query from a page's parameters, with everything that is not public taken out: market value
    filters and sorts, shelf locations, private collections, groupings."""
    text = (params.get("q") or "").strip()[:QUERY_MAX]
    filters: dict[str, Any] = {}
    for name in ("author", "subject", "tag", "publisher", "collection"):
        value = (params.get(name) or "").strip()[:QUERY_MAX]
        if value:
            filters[name] = value
    for name in ("year_from", "year_to"):
        year = _int(params.get(name), 1, 2100)
        if year:
            filters[name] = year
    if params.get("binding") in search.BINDING_FILTERS:
        filters["binding"] = params["binding"]
    if params.get("rarity") in search.RARITIES:
        filters["rarity"] = params["rarity"]
    query = search.parse(text, **filters)
    query.in_stock = query.in_stock or params.get("in_stock") in ("1", "on", "true")
    query.value_from = query.value_to = None
    query.location = None
    query.priced = None
    query.cover = None
    query.group = None
    if query.collection and not Collection.objects.filter(name__iexact=query.collection.strip(), public=True).exists():
        query.collection = None
    sort = params.get("sort")
    query.sort = sort if sort in PUBLIC_SORTS else (query.sort if query.sort in PUBLIC_SORTS else None)
    query.order = params.get("order") if params.get("order") in search.ORDERS else None
    query.limit, query.offset = PER_PAGE, (page - 1) * PER_PAGE
    return query


def browse(params: dict[str, str]) -> dict[str, Any]:
    """A page of the catalog: the books, how many, the filters in force and what else to narrow by."""
    page = _int(params.get("page"), 1, MAX_PAGE) or 1
    query = public_query(params, page=page)
    found = search.search(query)
    items = [listing(item) for item in found["items"]]
    return {"items": items, "total": found["total"], "page": page, "pages": min(MAX_PAGE, max(1, -(-found["total"] // PER_PAGE))),
            "sort": found["sort"], "order": found["order"], "fuzzy": found["fuzzy"], "facets": facets(query),
            "filters": {k: v for k, v in found["query"].items() if k in ("text", "author", "subject", "tag", "publisher", "collection",
                                                                          "year_from", "year_to", "binding", "rarity", "in_stock", "isbn")}}


def facets(query: search.Query) -> dict[str, Any]:
    """What a listing can be narrowed by, among the books its filters leave: kept for a few minutes."""
    shape = {k: v for k, v in query.__dict__.items() if k not in ("limit", "offset", "sort", "order", "terms")}
    key = "storefront:facets:" + hashlib.sha256(json.dumps(shape, sort_keys=True, default=str).encode()).hexdigest()[:32]
    found = cache.get(key)
    if found is None:
        raw = search.facets(query, limit=15)
        public = set(Collection.objects.filter(public=True).values_list(Lower("name"), flat=True))
        found = {
            "sections": raw["sections"], "subjects": raw["subjects"], "authors": raw["authors"], "decades": raw["decades"],
            "bindings": [b for b in raw["bindings"] if b["value"] != "unknown"],
            "collections": [c for c in raw["collections"] if c["books"] and c["value"].lower() in public],
            "in_stock": raw["show"]["in_stock"], "rare": raw["show"]["rare"],
        }
        cache.set(key, found, 300)
    return found


# ---------------------------------------------------------------- the home page

def home() -> dict[str, Any]:
    recent: list[int] = []
    for book_id in (Copy.objects.filter(status=Status.IN_STOCK, price_cents__isnull=False).order_by("-acquired_at", "-id")
                    .values_list("book_id", flat=True)[:300]):
        if book_id not in recent:
            recent.append(book_id)
        if len(recent) == 12:
            break
    stocked = Copy.objects.filter(book_id=OuterRef("book_id"), status=Status.IN_STOCK, price_cents__isnull=False)
    rare = list(BookRarity.objects.filter(level="rare").filter(Exists(stocked)).order_by("-score", "book_id").values_list("book_id", flat=True)[:8])
    collections = list(Collection.objects.filter(public=True).annotate(n=Count("entries")).filter(n__gt=0).order_by(Lower("name"))
                       .values("id", "name", "description", "n")[:24])
    for c in collections:
        c["slug"] = slug(c["name"], "collection")
    sections = list(Tag.objects.annotate(key=Lower("tag")).values("key").annotate(n=Count("id")).order_by("-n", "key")[:24])
    return {"new_arrivals": listings(recent), "rare_finds": listings(rare), "collections": collections, "sections": sections,
            "books": Book.objects.count()}


# ---------------------------------------------------------------- one book

def _edition(book_id: int) -> dict[str, Any] | None:
    row = (BookEdition.objects.filter(book_id=book_id).filter(Q(confirmed=True) | Q(probable=True)).order_by("-confirmed", "rank", "id")
           .values("confirmed", "publisher", "published_year", "physical_format", "pages", "isbn13", "series").first())
    return row


def _cards(book_id: int) -> list[dict[str, Any]]:
    """The inventory cards the book came from: a few of their typed fields, and the page image if the shop
    keeps the digitized cards (``BOOKSTORE_CARD_IMAGES``). Costs and suppliers are left off."""
    from ..intake.models import Scan, ScanStatus

    out = []
    have_images = current().card_images is not None
    for scan_id, raw in (Scan.objects.filter(book_id=book_id, source="card", status=ScanStatus.ACCEPTED).order_by("id")
                         .values_list("id", "raw")):
        card = raw.get("card") if isinstance(raw, dict) else None
        if not isinstance(card, dict):
            continue
        received = [r.get("date") for r in card.get("received") or [] if isinstance(r, dict) and r.get("date")]
        out.append({"scan_id": scan_id, "image": have_images and bool(raw.get("image")), "title": card.get("title"),
                    "author": card.get("author") or ", ".join(card.get("authors") or []), "publisher": card.get("publisher"),
                    "section": card.get("section"), "binding": card.get("binding"), "list_price": card.get("list_price"),
                    "received": received})
    return out


def card_image(book_id: int, scan_id: int):
    """The path of an accepted card's page image under ``BOOKSTORE_CARD_IMAGES``, or None."""
    from ..intake.models import Scan, ScanStatus

    root = current().card_images
    raw = (Scan.objects.filter(id=scan_id, book_id=book_id, source="card", status=ScanStatus.ACCEPTED)
           .values_list("raw", flat=True).first())
    name = raw.get("image") if isinstance(raw, dict) else None
    if root is None or not isinstance(name, str) or not name:
        return None
    root = root.resolve()
    where = (root / name).resolve()
    if not where.is_relative_to(root) or not where.is_file() or where.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        return None
    return where


def copies_for_sale(book_id: int) -> list[dict[str, Any]]:
    return [{"sku": c.sku, "condition": CONDITIONS.get(c.condition, c.condition), "condition_code": c.condition,
             "jacket": CONDITIONS.get(c.jacket_condition) if c.jacket_condition else None, "first_edition": c.first_edition,
             "signed": c.signed, "notes": c.condition_notes, "price_cents": c.price_cents}
            for c in Copy.objects.filter(book_id=book_id, status=Status.IN_STOCK, price_cents__isnull=False).order_by("price_cents", "id")]


def related(book_id: int, *, limit: int = 6) -> list[dict[str, Any]]:
    """Books near this one: by meaning too when it has an embedding, else what they share."""
    from ..library import ai

    model = current().embed_model
    use = model if BookEmbedding.objects.filter(book_id=book_id, model=model).exists() else None
    return [listing(item) for item in ai.related(book_id, limit=limit, model=use)]


def book(book_id: int) -> dict[str, Any] | None:
    found = Book.objects.filter(id=book_id).first()
    if found is None:
        return None
    authors = list(BookAuthor.objects.filter(book_id=book_id).order_by("position", "id").values("author_id", "author__name"))
    subjects = sorted(BookSubject.objects.filter(book_id=book_id).values("subject_id", "subject__name"), key=lambda s: s["subject__name"].lower())
    rarity = BookRarity.objects.filter(book_id=book_id).values_list("level", flat=True).first()
    return {
        "id": found.id, "title": found.title, "subtitle": found.subtitle, "slug": slug(found.title), "description": found.description,
        "publisher": found.publisher, "published_year": found.published_year, "pages": found.pages, "language": found.language,
        "binding": (found.binding or "").replace("_", " ") or None, "isbn13": found.isbn13, "isbn10": found.isbn10, "cover": covered(found.cover_url),
        "authors": [{"id": a["author_id"], "name": a["author__name"], "slug": slug(a["author__name"], "author")} for a in authors],
        "subjects": [{"id": s["subject_id"], "name": s["subject__name"], "slug": slug(s["subject__name"], "subject")} for s in subjects],
        "sections": sorted({t.lower() for t in Tag.objects.filter(book_id=book_id).values_list("tag", flat=True)}),
        "collections": [{"id": c["id"], "name": c["name"], "slug": slug(c["name"], "collection")}
                        for c in Collection.objects.filter(entries__book_id=book_id, public=True).order_by(Lower("name")).values("id", "name")],
        "edition": _edition(book_id), "cards": _cards(book_id), "rarity": rarity, "copies": copies_for_sale(book_id),
        "has_text": BookText.objects.filter(book_id=book_id).exists(),
    }


def jsonld(detail: dict[str, Any], url: str, currency: str) -> str:
    """The book as schema.org JSON-LD: a Book, with an Offer for each copy for sale. Escaped so it cannot
    close its script element."""
    data: dict[str, Any] = {"@context": "https://schema.org", "@type": "Book", "name": detail["title"], "url": url}
    if detail["authors"]:
        data["author"] = [{"@type": "Person", "name": a["name"]} for a in detail["authors"]]
    for key, value in (("isbn", detail["isbn13"]), ("publisher", detail["publisher"]), ("numberOfPages", detail["pages"]),
                       ("inLanguage", detail["language"]), ("description", (detail["description"] or "")[:500] or None),
                       ("datePublished", str(detail["published_year"]) if detail["published_year"] else None), ("image", detail["cover"])):
        if value:
            data[key] = {"@type": "Organization", "name": value} if key == "publisher" else value
    if detail["subjects"]:
        data["about"] = [s["name"] for s in detail["subjects"][:10]]
    if detail["copies"]:
        data["offers"] = [{"@type": "Offer", "sku": c["sku"], "price": f"{c['price_cents'] / 100:.2f}", "priceCurrency": currency,
                           "availability": "https://schema.org/InStock", "url": url,
                           "itemCondition": "https://schema.org/NewCondition" if c["condition_code"] == "new" else "https://schema.org/UsedCondition"}
                          for c in detail["copies"]]
    text = json.dumps(data, ensure_ascii=False)
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


# ---------------------------------------------------------------- authors, subjects, collections

def _page_of(book_ids_query, page: int) -> tuple[list[dict[str, Any]], int]:
    total = book_ids_query.count()
    ids = list(book_ids_query.order_by("sort_title", "id").values_list("id", flat=True)[(page - 1) * PER_PAGE: page * PER_PAGE])
    return listings(ids), total


def author(author_id: int, page: int = 1) -> dict[str, Any] | None:
    found = Author.objects.filter(id=author_id).values("id", "name").first()
    if found is None:
        return None
    items, total = _page_of(Book.objects.filter(book_authors__author_id=author_id).distinct(), page)
    return {**found, "slug": slug(found["name"], "author"), "items": items, "total": total}


def subject(subject_id: int, page: int = 1) -> dict[str, Any] | None:
    found = Subject.objects.filter(id=subject_id).values("id", "name").first()
    if found is None:
        return None
    items, total = _page_of(Book.objects.filter(book_subjects__subject_id=subject_id).distinct(), page)
    return {**found, "slug": slug(found["name"], "subject"), "items": items, "total": total}


def collection(collection_id: int, page: int = 1) -> dict[str, Any] | None:
    found = Collection.objects.filter(id=collection_id, public=True).values("id", "name", "description").first()
    if found is None:
        return None
    items, total = _page_of(Book.objects.filter(collection_entries__collection_id=collection_id).distinct(), page)
    return {**found, "slug": slug(found["name"], "collection"), "items": items, "total": total}


# ---------------------------------------------------------------- search inside the books

def segments(snippet: str) -> list[dict[str, Any]]:
    """A snippet as text runs, the matched words marked, for a template to set as text (never as HTML)."""
    out, at = [], 0
    for m in _MARKED.finditer(snippet):
        if m.start() > at:
            out.append({"text": snippet[at:m.start()], "mark": False})
        out.append({"text": m.group(1), "mark": True})
        at = m.end()
    if at < len(snippet):
        out.append({"text": snippet[at:], "mark": False})
    for part in out:
        part["text"] = part["text"].replace(booktext.SNIPPET_OPEN, "").replace(booktext.SNIPPET_CLOSE, "")
    return out


def clip(snippet: str, page_words: int) -> str:
    """At most ``SNIPPET_WORDS`` words around the first match, and never more than half of a short page."""
    cap = min(SNIPPET_WORDS, max(4, page_words // 2))
    words = snippet.split()
    if len(words) <= cap:
        return " ".join(words)
    first = next((i for i, w in enumerate(words) if booktext.SNIPPET_OPEN in w), 0)
    start = max(0, min(first - cap // 3, len(words) - cap))
    piece = words[start:start + cap]
    return ("… " if start else "") + " ".join(piece) + (" …" if start + cap < len(words) else "")


def inside(text: str, *, book_id: int | None = None, page: int = 1) -> dict[str, Any]:
    """Books whose scanned pages have the words, best first, ``INSIDE_BOOKS_PER_PAGE`` to a page, each with
    up to ``SNIPPETS_PER_BOOK`` snippets from its best pages."""
    text = (text or "").strip()[:QUERY_MAX]
    empty = {"items": [], "total": 0, "page": page, "pages": 1, "q": text}
    if not re.search(r"\w", text):
        return empty
    query = SearchQuery(text, config=booktext.SEARCH_CONFIG, search_type="websearch")
    pages = BookPage.objects.filter(search_vector=query).exclude(status__in=booktext.UNREADABLE)
    if book_id is not None:
        pages = pages.filter(text__book_id=book_id)
    rank = SearchRank(F("search_vector"), query)
    books = pages.values(book=F("text__book_id")).annotate(best=Max(rank)).order_by("-best", "book")
    total = books.count()
    chosen = [row["book"] for row in books[(page - 1) * INSIDE_BOOKS_PER_PAGE: page * INSIDE_BOOKS_PER_PAGE]]
    if not chosen:
        return {**empty, "total": total}
    best = list(pages.filter(text__book_id__in=chosen)
                .annotate(r=rank, n=Window(RowNumber(), partition_by=[F("text__book_id")], order_by=[rank.desc(), F("id").asc()]))
                .filter(n__lte=SNIPPETS_PER_BOOK).values("id", "sequence", "page_label", "chapter", book=F("text__book_id")))
    lit = {r["id"]: r for r in BookPage.objects.filter(id__in=[b["id"] for b in best]).annotate(
        snippet=SearchHeadline("body", query, config=booktext.SEARCH_CONFIG, start_sel=booktext.SNIPPET_OPEN,
                               stop_sel=booktext.SNIPPET_CLOSE, **booktext.HEADLINE)).values("id", "snippet", "body")}
    found: dict[int, list[dict[str, Any]]] = {}
    for row in best:
        r = lit[row["id"]]
        found.setdefault(row["book"], []).append({
            "page": row["page_label"] or str(row["sequence"]), "chapter": row["chapter"],
            "segments": segments(clip(r["snippet"], len(r["body"].split())))})
    by_id = {item["id"]: item for item in listings(chosen)}
    items = [{"book": by_id[b], "snippets": found.get(b, [])[:SNIPPETS_PER_BOOK]} for b in chosen if b in by_id]
    return {"items": items, "total": total, "page": page, "pages": min(INSIDE_MAX_PAGE, max(1, -(-total // INSIDE_BOOKS_PER_PAGE))), "q": text}


def customer_order(order) -> dict[str, Any]:
    """An order as its buyer may see it (the order page, the emails): fields chosen by name, so the shop's
    costs, notes, attention reasons, payment references and staff never reach a customer."""
    from ..sales.services import order_dict

    data = order_dict(order)
    keep = ("id", "number", "status", "payment_status", "fulfilment", "email", "name", "currency", "subtotal_cents", "discount_cents",
            "shipping_cents", "tax_cents", "total_cents", "shipping_address", "created_at", "placed_at", "fulfilled_at", "cancelled_at")
    view = {k: data[k] for k in keep}
    view["lines"] = [{k: line[k] for k in ("title", "sku", "condition", "price_cents", "returned_at")}
                     for line in data["lines"] if line["active"] or line["returned_at"]]
    view["refunds"] = [{"amount_cents": r["amount_cents"], "created_at": r["created_at"]} for r in data["refunds"]]
    view["shipments"] = [{k: s[k] for k in ("carrier", "service", "tracking_number", "shipped_at")} for s in data["shipments"]]
    return view
