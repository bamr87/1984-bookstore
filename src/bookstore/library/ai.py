"""AI over the catalog, on a local Ollama: embeddings, search by meaning, related books, and questions.

Every book gets an embedding of what is known about it (title, authors, subjects, description, the
card's shelf section and publisher), kept in ``book_embeddings`` (pgvector) at unit length with the
model that made it. A search by meaning embeds the query and asks Postgres for the nearest books by
cosine distance, among vectors from the same model. ``related`` blends what books share (authors,
subjects, shelf sections) with how close their embeddings are. A book scanned page by page
(``library.services``) also gets an embedding per page, in ``page_embeddings``, so a search by meaning
can land on the passage. ``ask`` retrieves the books, and the pages inside them, most relevant to a
question and has the chat model answer from them alone, citing books by id; an answer can only cite
books it was given.

Nothing here runs unless ``BOOKSTORE_OLLAMA_URL`` is set, or, for questions, the Claude API
(``BOOKSTORE_CHAT_PROVIDER=anthropic``). The models default to ``nomic-embed-text`` and ``qwen3:8b``; the
client is ``core.llm.Ollama``, or ``core.llm.Assistant`` for another chat provider.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from typing import Any, Callable

from django.db import transaction
from django.db.models import Count, F
from django.utils import timezone
from pgvector.django import CosineDistance

from ..catalog.models import Book, BookAuthor, BookEmbedding, BookSubject, Tag
from ..catalog.services import get_books
from ..conf import Settings, current
from ..core import llm
from ..core.llm import AIUnavailable, Assistant, Ollama
from . import services as booktext
from .models import BookPage, PageEmbedding

__all__ = ["AIUnavailable", "Ollama", "ask", "embed_catalog", "embed_pages", "ollama", "related", "semantic_inside", "semantic_search"]

_clients: dict[tuple[str | None, str, str], Ollama] = {}
_clients_lock = threading.Lock()


def ollama(settings: Settings | None = None) -> Ollama | Assistant:
    """The client for these settings (the running ones by default): the shared Ollama, one connection pool
    per process, or, when ``BOOKSTORE_CHAT_PROVIDER`` names another chat provider, that provider for chat
    with Ollama (if it is on) for embeddings. Raises ``AIUnavailable`` when neither can answer."""
    settings = settings or current()
    if settings.chat_provider == "anthropic":
        return Assistant(settings, embedder=_ollama(settings) if settings.ollama_url else None, chatter=llm.anthropic(settings))
    return _ollama(settings)


def _ollama(settings: Settings) -> Ollama:
    key = (settings.ollama_url, settings.embed_model, settings.chat_model)
    with _clients_lock:
        client = _clients.get(key)
        if client is None:
            client = _clients[key] = Ollama(settings)
    return client


# ---------------------------------------------------------------- embeddings

def book_text(book: dict[str, Any]) -> str:
    parts = [book["title"] + (f": {book['subtitle']}" if book.get("subtitle") else "")]
    if book.get("authors"):
        parts.append("by " + ", ".join(book["authors"][:4]))
    if book.get("published_year"):
        parts.append(f"first published {book['published_year']}")
    if book.get("publisher"):
        parts.append(f"publisher {book['publisher']}")
    if book.get("subjects"):
        parts.append("subjects: " + "; ".join(book["subjects"][:15]))
    if book.get("tags"):
        parts.append("shelved under: " + ", ".join(book["tags"]))
    if book.get("description"):
        parts.append(book["description"][:800])
    return ". ".join(parts)


def _unit(vector: Any) -> list[float]:
    """A vector scaled to unit length (cosine distance then reads as 1 minus the dot product)."""
    values = [float(x) for x in vector]
    norm = math.sqrt(sum(x * x for x in values)) or 1.0
    return [x / norm for x in values]


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


def embed_catalog(ollama: Ollama, *, batch: int = 32, limit: int | None = None, force: bool = False,
                  progress: Callable[[int, int], None] | None = None) -> dict[str, int]:
    """Embed every book whose text changed since it was last embedded (or all, with ``force``)."""
    have = dict(BookEmbedding.objects.filter(model=ollama.embed_model).values_list("book_id", "text_hash"))
    ids = list(Book.objects.order_by("id").values_list("id", flat=True))
    todo: list[tuple[int, str, str]] = []
    for i in range(0, len(ids), 500):
        for book in get_books(ids[i:i + 500]):
            text = book_text(book)
            digest = _digest(text)
            if force or have.get(book["id"]) != digest:
                todo.append((book["id"], text, digest))
            if limit and len(todo) >= limit:
                break
        if limit and len(todo) >= limit:
            break
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vectors = ollama.embed([t for _, t, _ in chunk])
        stamp = timezone.now()
        with transaction.atomic():
            BookEmbedding.objects.bulk_create(
                [BookEmbedding(book_id=bid, model=ollama.embed_model, dims=len(v), vector=_unit(v), text_hash=digest, embedded_at=stamp)
                 for (bid, _, digest), v in zip(chunk, vectors, strict=True)],
                update_conflicts=True, unique_fields=["book"], update_fields=["model", "dims", "vector", "text_hash", "embedded_at"])
        done += len(chunk)
        if progress:
            progress(done, len(todo))
    return {"embedded": done, "books": len(ids)}


# ---------------------------------------------------------------- pages inside the books

PAGE_TEXT_LIMIT = 4000      # characters of a page that are embedded (nomic-embed-text reads 8k tokens; a page is ~2k chars)
PAGE_MIN_CHARS = 40         # shorter pages (a blank verso, a lone page number) are not worth an embedding


def page_text(title: str, row: dict[str, Any]) -> str:
    where = " · ".join(x for x in (title, row["chapter"], f"p. {row['page_label']}" if row["page_label"] else None) if x)
    return f"{where}\n{row['text'][:PAGE_TEXT_LIMIT]}"


def embed_pages(ollama: Ollama, *, batch: int = 16, limit: int | None = None, force: bool = False,
                progress: Callable[[int, int], None] | None = None) -> dict[str, int]:
    """Embed every readable page whose text changed since it was last embedded."""
    have = dict(PageEmbedding.objects.filter(model=ollama.embed_model).values_list("page_id", "text_hash"))
    todo: list[tuple[int, str, str]] = []
    pages = (BookPage.objects.exclude(status__in=booktext.UNREADABLE).order_by("id")
             .values("id", "page_label", "chapter", "body", title=F("text__book__title")))
    for row in pages.iterator(chunk_size=500):
        if len(row["body"]) < PAGE_MIN_CHARS:
            continue
        text = page_text(row["title"], {**row, "text": row["body"]})
        digest = _digest(text)
        if force or have.get(row["id"]) != digest:
            todo.append((row["id"], text, digest))
        if limit and len(todo) >= limit:
            break
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vectors = ollama.embed([t for _, t, _ in chunk])
        stamp = timezone.now()
        with transaction.atomic():
            PageEmbedding.objects.bulk_create(
                [PageEmbedding(page_id=pid, model=ollama.embed_model, dims=len(v), vector=_unit(v), text_hash=digest, embedded_at=stamp)
                 for (pid, _, digest), v in zip(chunk, vectors, strict=True)],
                update_conflicts=True, unique_fields=["page"], update_fields=["model", "dims", "vector", "text_hash", "embedded_at"])
        done += len(chunk)
        if progress:
            progress(done, len(todo))
    return {"embedded": done, "pages": BookPage.objects.count()}


def semantic_inside(ollama: Ollama, text: str, *, limit: int = 10, book_id: int | None = None) -> list[dict[str, Any]]:
    """Pages inside the books closest in meaning to ``text`` (optionally inside one book)."""
    if not PageEmbedding.objects.filter(model=ollama.embed_model).exists():
        return []
    vector = _unit(ollama.embed([text], query=True)[0])
    near = PageEmbedding.objects.filter(model=ollama.embed_model, dims=len(vector))
    if book_id is not None:
        near = near.filter(page__text__book_id=book_id)
    scored = list(near.annotate(distance=CosineDistance("vector", vector)).order_by("distance", "page_id")
                  .values_list("page_id", "distance")[:limit])
    rows = booktext.page_rows([pid for pid, _ in scored])
    out = []
    for pid, distance in scored:
        r = rows.get(pid)
        if r is None:
            continue
        out.append({"book_id": r["book_id"], "title": r["title"], "page_row_id": pid, "sequence": r["sequence"],
                    "page_label": r["page_label"], "chapter": r["chapter"], "status": r["status"],
                    "excerpt": booktext.excerpt(r["text"], text, 400), "score": round(1.0 - distance, 4)})
    return out


def _nearest(model: str, query: Any, *, limit: int, exclude: set[int] = frozenset()) -> list[tuple[int, float]]:
    """The books whose embeddings (by ``model``) are closest to ``query``, with their cosine similarity."""
    vector = _unit(query)
    rows = (BookEmbedding.objects.filter(model=model, dims=len(vector)).exclude(book_id__in=exclude)
            .annotate(distance=CosineDistance("vector", vector)).order_by("distance", "book_id").values_list("book_id", "distance")[:limit])
    return [(book_id, 1.0 - distance) for book_id, distance in rows]


def semantic_search(ollama: Ollama, text: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """Books by meaning: the query's embedding against every book's."""
    from ..catalog import search

    vector = ollama.embed([text], query=True)[0]
    out = []
    for book_id, score in _nearest(ollama.embed_model, vector, limit=limit):
        item = search.summary(book_id)
        item["score"] = round(score, 4)
        out.append(item)
    return out


# ---------------------------------------------------------------- related books

def related(book_id: int, *, limit: int = 8, model: str | None = None) -> list[dict[str, Any]]:
    """Books in the shop near this one: shared authors (3 each), subjects (1 each, less for common ones),
    shelf sections (1 each), plus up to 3 for how close their embeddings are, when there are embeddings."""
    from ..catalog import search

    scores: dict[int, float] = {}
    reasons: dict[int, list[str]] = {}

    def add(other: int, points: float, why: str) -> None:
        if other == book_id:
            return
        scores[other] = scores.get(other, 0.0) + points
        if why not in reasons.setdefault(other, []) and len(reasons[other]) < 4:
            reasons[other].append(why)

    mine = BookAuthor.objects.filter(book_id=book_id)
    for other, name in (BookAuthor.objects.filter(author_id__in=mine.values("author_id")).order_by("book_id", "position")
                        .values_list("book_id", "author__name")):
        add(other, 3.0, f"also by {name}")
    my_subjects = BookSubject.objects.filter(book_id=book_id).values("subject_id")
    counts = dict(BookSubject.objects.filter(subject_id__in=my_subjects).values("subject_id").annotate(n=Count("id"))
                  .values_list("subject_id", "n"))
    for other, subject_id, name in (BookSubject.objects.filter(subject_id__in=my_subjects).order_by("book_id", "subject__name")
                                    .values_list("book_id", "subject_id", "subject__name")):
        add(other, 1.0 / math.log2(2 + counts[subject_id]) * 2, f"subject: {name}")
    my_tags = list(Tag.objects.filter(book_id=book_id).values_list("tag", flat=True))
    for other, tag in Tag.objects.filter(tag__in=my_tags).order_by("book_id", "tag").values_list("book_id", "tag"):
        add(other, 1.0, f"shelved in {tag}")
    if model:
        vector = BookEmbedding.objects.filter(book_id=book_id, model=model).values_list("vector", flat=True).first()
        if vector is not None:
            for other, sim in _nearest(model, vector, limit=limit * 3, exclude={book_id}):
                if sim > 0.5:
                    add(other, 3.0 * (sim - 0.5) / 0.5, f"similar ({sim:.2f})")
    best = sorted(scores, key=lambda b: (-scores[b], b))[:limit]
    out = []
    for other in best:
        item = search.summary(other)
        item["score"], item["reasons"] = round(scores[other], 3), reasons[other]
        out.append(item)
    return out


# ---------------------------------------------------------------- questions

ASK_SYSTEM = """You are the catalog assistant of a used bookstore. Answer the question using ONLY the books listed
below, which come from the shop's own catalog. Some books come with passages from their own pages; you may
draw on those, quoting briefly, and name the page. Cite every book you mention by its id in square brackets, like [12]. If the
listed books do not answer the question, say so plainly; never invent a book, author, date, price or quotation.
Be brief: a few sentences, or a short list."""

ASK_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}, "book_ids": {"type": "array", "items": {"type": "integer"}}},
              "required": ["answer", "book_ids"]}


def _context(ids: list[int], passages: dict[int, list[dict[str, Any]]] | None = None) -> str:
    from ..intake.models import Scan

    cards: dict[int, dict[str, Any]] = {}
    for book_id, raw in Scan.objects.filter(book_id__in=ids, source="card").order_by("book_id", "id").distinct("book_id").values_list("book_id", "raw"):
        card = raw.get("card") if isinstance(raw, dict) else None
        if isinstance(card, dict):
            cards[book_id] = card
    lines = []
    for book in get_books(ids):
        bid = book["id"]
        card_bits = ""
        c = cards.get(bid)
        if c:
            card_bits = "; card: " + ", ".join(f"{k} {c[k]}" for k in ("list_price", "binding", "section") if c.get(k))
            received = [r.get("date") for r in c.get("received") or [] if isinstance(r, dict) and r.get("date")]
            if received:
                card_bits += f", received {', '.join(received)}"
        lines.append(f"[{bid}] {book_text(book)[:500]}{card_bits}")
        for p in (passages or {}).get(bid, []):
            where = ", ".join(x for x in (f"p. {p['page_label']}" if p.get("page_label") else f"page {p['sequence']}", p.get("chapter")) if x)
            lines.append(f"    from its pages ({where}): \"{p['excerpt']}\"")
    return "\n".join(lines)


def _passages(ollama: Ollama, question: str, *, k: int = 6) -> list[dict[str, Any]]:
    """Pages inside the books that bear on a question: by meaning where pages are embedded, and by words."""
    found: list[dict[str, Any]] = []
    try:
        found = semantic_inside(ollama, question, limit=k)
    except AIUnavailable:
        pass   # the embedding model is down: the words still find passages
    seen = {p["page_row_id"] for p in found}
    hits = booktext.search_inside(question, limit=k, any_word=True)["items"]
    rows = booktext.page_rows([h["page_row_id"] for h in hits if h["page_row_id"] not in seen])
    for h in hits:
        r = rows.get(h["page_row_id"])
        if r is not None:
            found.append({"book_id": r["book_id"], "title": r["title"], "page_row_id": r["id"], "sequence": r["sequence"],
                          "page_label": r["page_label"], "chapter": r["chapter"], "status": r["status"],
                          "excerpt": booktext.excerpt(r["text"], question, 400)})
    return found


def ask(ollama: Ollama, question: str, *, k: int = 12) -> dict[str, Any]:
    """Answer a question from the catalog: retrieve by meaning and by words, then let the model answer
    from those books only. Returns the answer and the cited books (only books that were retrieved)."""
    from ..catalog import search

    question = question.strip()
    if not question:
        raise ValueError("ask a question")
    ids: list[int] = []
    try:
        for item in semantic_search(ollama, question, limit=k):
            ids.append(int(item["id"]))
    except AIUnavailable:
        pass   # the embedding model is down: the words still retrieve books
    words = " ".join(re.findall(r"\w{3,}", question))
    if words:
        for item in search.search(search.parse(words, limit=k))["items"]:
            if int(item["id"]) not in ids:
                ids.append(int(item["id"]))
    ids = ids[: k + 6]
    by_book: dict[int, list[dict[str, Any]]] = {}
    for p in _passages(ollama, question):
        if len(by_book.setdefault(p["book_id"], [])) < 3:
            by_book[p["book_id"]].append(p)
        if p["book_id"] not in ids:
            ids.append(p["book_id"])
    if not ids:
        return {"answer": "The catalog has nothing that matches that question.", "books": [], "retrieved": 0, "passages": []}
    raw = ollama.chat(ASK_SYSTEM, f"Books:\n{_context(ids, by_book)}\n\nQuestion: {question}", schema=ASK_SCHEMA)
    try:
        reply = json.loads(raw)
    except ValueError:
        reply = {"answer": raw, "book_ids": []}
    if not isinstance(reply, dict):
        reply = {"answer": str(reply), "book_ids": []}
    cited = [b for b in dict.fromkeys(int(x) for x in reply.get("book_ids") or [] if str(x).lstrip("-").isdigit()) if b in ids]
    for found in re.findall(r"\[(\d+)\]", reply.get("answer") or ""):
        if int(found) in ids and int(found) not in cited:
            cited.append(int(found))
    return {"answer": reply.get("answer") or "", "books": [search.summary(b) for b in cited], "retrieved": len(ids),
            "passages": [p for b in cited for p in by_book.get(b, [])], "model": ollama.chat_model}
