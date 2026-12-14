"""AI over the catalog, on a local Ollama: embeddings, search by meaning, related books, and questions.

Every book gets an embedding of what is known about it (title, authors, subjects, description, the
card's shelf section and publisher), kept in ``book_embeddings``. A search by meaning embeds the query
and ranks books by cosine similarity. ``related`` blends what books share (authors, subjects, shelf
sections) with how close their embeddings are. A book scanned page by page (``booktext``) also gets
an embedding per page, in ``page_embeddings``, so a search by meaning can land on the passage.
``ask`` retrieves the books, and the pages inside them, most relevant to a question and has the chat
model answer from them alone, citing books by id; an answer can only cite books it was given.

Nothing here runs unless ``BOOKSTORE_OLLAMA_URL`` is set. The models default to ``nomic-embed-text``
and ``qwen3:8b``.
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
import re
import sqlite3
import threading
from array import array
from typing import Any

import httpx

from . import booktext, catalog, search
from .config import Settings
from .db import now, transaction

DOC_PREFIX = "search_document: "     # nomic-embed-text is trained with task prefixes
QUERY_PREFIX = "search_query: "


class AIUnavailable(RuntimeError):
    pass


class Ollama:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if not settings.ollama_url:
            raise AIUnavailable("AI is off: set BOOKSTORE_OLLAMA_URL (e.g. http://127.0.0.1:11434)")
        self.url = settings.ollama_url.rstrip("/")
        self.embed_model = settings.embed_model
        self.chat_model = settings.chat_model
        self.client = client or httpx.Client(timeout=180)

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        prefix = QUERY_PREFIX if query else DOC_PREFIX
        prefixed = [prefix + t for t in texts] if "nomic" in self.embed_model else texts
        try:
            resp = self.client.post(f"{self.url}/api/embed", json={"model": self.embed_model, "input": prefixed, "keep_alive": "30m"})
            resp.raise_for_status()
            return resp.json()["embeddings"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AIUnavailable(f"embedding failed: {exc}") from exc

    def chat(self, system: str, user: str, *, schema: dict | None = None, temperature: float = 0.2) -> str:
        body: dict[str, Any] = {"model": self.chat_model, "stream": False, "think": False, "keep_alive": "30m",
                                "options": {"temperature": temperature, "num_ctx": 8192},
                                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if schema:
            body["format"] = schema
        try:
            resp = self.client.post(f"{self.url}/api/chat", json=body)
            resp.raise_for_status()
            return resp.json()["message"]["content"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AIUnavailable(f"the chat model failed: {exc}") from exc

    def close(self) -> None:
        self.client.close()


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


def _pack(vector: list[float]) -> bytes:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return array("f", (x / norm for x in vector)).tobytes()


def _unpack(blob: bytes) -> array:
    vec = array("f")
    vec.frombytes(blob)
    return vec


def embed_catalog(conn: sqlite3.Connection, ollama: Ollama, *, batch: int = 32, limit: int | None = None,
                  force: bool = False, progress: Any = None) -> dict[str, int]:
    """Embed every book whose text changed since it was last embedded (or all, with ``force``)."""
    have = {r["book_id"]: r["text_hash"] for r in conn.execute("SELECT book_id, text_hash FROM book_embeddings WHERE model = ?",
                                                                (ollama.embed_model,))}
    todo: list[tuple[int, str, str]] = []
    for row in conn.execute("SELECT id FROM books ORDER BY id"):
        book = catalog.get_book(conn, row["id"])
        if book is None:
            continue
        text = book_text(book)
        digest = hashlib.sha1(text.encode()).hexdigest()
        if force or have.get(book["id"]) != digest:
            todo.append((book["id"], text, digest))
        if limit and len(todo) >= limit:
            break
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vectors = ollama.embed([t for _, t, _ in chunk])
        with transaction(conn):
            conn.executemany(
                "INSERT OR REPLACE INTO book_embeddings (book_id, model, dims, vector, text_hash, embedded_at) VALUES (?,?,?,?,?,?)",
                [(bid, ollama.embed_model, len(v), _pack(v), digest, now()) for (bid, _, digest), v in zip(chunk, vectors, strict=True)])
        done += len(chunk)
        if progress:
            progress(done, len(todo))
    _CACHE.clear()
    return {"embedded": done, "books": conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]}


# ---------------------------------------------------------------- pages inside the books

PAGE_TEXT_LIMIT = 4000      # characters of a page that are embedded (nomic-embed-text reads 8k tokens; a page is ~2k chars)


def page_text(title: str, row: sqlite3.Row | dict[str, Any]) -> str:
    where = " · ".join(x for x in (title, row["chapter"], f"p. {row['page_label']}" if row["page_label"] else None) if x)
    return f"{where}\n{row['text'][:PAGE_TEXT_LIMIT]}"


def embed_pages(conn: sqlite3.Connection, ollama: Ollama, *, batch: int = 16, limit: int | None = None,
                force: bool = False, progress: Any = None) -> dict[str, int]:
    """Embed every readable page whose text changed since it was last embedded."""
    have = {r["page_row_id"]: r["text_hash"] for r in conn.execute(
        "SELECT page_row_id, text_hash FROM page_embeddings WHERE model = ?", (ollama.embed_model,))}
    todo: list[tuple[int, str, str]] = []
    for row in conn.execute(f"""SELECT p.id, p.page_label, p.chapter, p.text, b.title FROM book_pages p
                               JOIN book_texts t ON t.id = p.text_id JOIN books b ON b.id = t.book_id
                               WHERE length(p.text) >= 40 AND p.status NOT IN ({",".join("?" * len(booktext.UNREADABLE))})
                               ORDER BY p.id""", booktext.UNREADABLE):
        text = page_text(row["title"], row)
        digest = hashlib.sha1(text.encode()).hexdigest()
        if force or have.get(row["id"]) != digest:
            todo.append((row["id"], text, digest))
        if limit and len(todo) >= limit:
            break
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vectors = ollama.embed([t for _, t, _ in chunk])
        with transaction(conn):
            conn.executemany(
                "INSERT OR REPLACE INTO page_embeddings (page_row_id, model, dims, vector, text_hash, embedded_at) VALUES (?,?,?,?,?,?)",
                [(pid, ollama.embed_model, len(v), _pack(v), digest, now()) for (pid, _, digest), v in zip(chunk, vectors, strict=True)])
        done += len(chunk)
        if progress:
            progress(done, len(todo))
    _CACHE.clear()
    return {"embedded": done, "pages": conn.execute("SELECT COUNT(*) FROM book_pages").fetchone()[0]}


def semantic_inside(conn: sqlite3.Connection, ollama: Ollama, text: str, *, limit: int = 10,
                    book_id: int | None = None) -> list[dict[str, Any]]:
    """Pages inside the books closest in meaning to ``text`` (optionally inside one book)."""
    if not conn.execute("SELECT 1 FROM page_embeddings WHERE model = ? LIMIT 1", (ollama.embed_model,)).fetchone():
        return []
    vector = ollama.embed([text], query=True)[0]
    allowed = None
    if book_id is not None:
        allowed = {r[0] for r in conn.execute(
            "SELECT p.id FROM book_pages p JOIN book_texts t ON t.id = p.text_id WHERE t.book_id = ?", (book_id,))}
    q = _unpack(_pack(list(vector)))
    scored = [(pid, sum(map(operator.mul, q, vec))) for pid, vec in _vectors(conn, ollama.embed_model, pages=True)
              if allowed is None or pid in allowed]
    scored.sort(key=lambda x: x[1], reverse=True)
    rows = booktext.page_rows(conn, [pid for pid, _ in scored[:limit]])
    out = []
    for pid, score in scored[:limit]:
        r = rows.get(pid)
        if r is None:
            continue
        out.append({"book_id": r["book_id"], "title": r["title"], "page_row_id": pid, "sequence": r["sequence"],
                    "page_label": r["page_label"], "chapter": r["chapter"], "status": r["status"],
                    "excerpt": booktext.excerpt(r["text"], text, 400), "score": round(score, 4)})
    return out


_CACHE: dict[tuple[str, str, bool], tuple[int, list[tuple[int, array]]]] = {}
_CACHE_LOCK = threading.Lock()


def _vectors(conn: sqlite3.Connection, model: str, *, pages: bool = False) -> list[tuple[int, array]]:
    """Every book's (or, with ``pages``, every page's) vector for ``model``, cached in memory until the table changes."""
    table, key_column = ("page_embeddings", "page_row_id") if pages else ("book_embeddings", "book_id")
    stamp = conn.execute(f"SELECT COUNT(*), MAX(embedded_at) FROM {table} WHERE model = ?", (model,)).fetchone()
    key = (str(id(conn)), model, pages)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        version = hash(tuple(stamp))
        if cached is None or cached[0] != version:
            rows = [(r[key_column], _unpack(r["vector"])) for r in conn.execute(
                f"SELECT {key_column}, vector FROM {table} WHERE model = ?", (model,))]
            cached = (version, rows)
            _CACHE[key] = cached
        return cached[1]


def _nearest(conn: sqlite3.Connection, model: str, query: list[float] | array, *, limit: int, exclude: set[int] = frozenset()) -> list[tuple[int, float]]:
    q = _unpack(_pack(list(query)))
    scored = [(bid, sum(map(operator.mul, q, vec))) for bid, vec in _vectors(conn, model) if bid not in exclude]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]


def semantic_search(conn: sqlite3.Connection, ollama: Ollama, text: str, *, limit: int = 20) -> list[dict[str, Any]]:
    vector = ollama.embed([text], query=True)[0]
    out = []
    for book_id, score in _nearest(conn, ollama.embed_model, vector, limit=limit):
        item = search.summary(conn, book_id)
        item["score"] = round(score, 4)
        out.append(item)
    return out


# ---------------------------------------------------------------- related books

def related(conn: sqlite3.Connection, book_id: int, *, limit: int = 8, model: str | None = None) -> list[dict[str, Any]]:
    """Books in the shop near this one: shared authors (3 each), subjects (1 each), shelf sections
    (1 each), plus up to 3 for how close their embeddings are, when there are embeddings."""
    scores: dict[int, float] = {}
    reasons: dict[int, list[str]] = {}

    def add(other: int, points: float, why: str) -> None:
        if other == book_id:
            return
        scores[other] = scores.get(other, 0.0) + points
        if why not in reasons.setdefault(other, []) and len(reasons[other]) < 4:
            reasons[other].append(why)

    for r in conn.execute("""SELECT o.book_id, a.name FROM book_authors me JOIN book_authors o ON o.author_id = me.author_id
                             JOIN authors a ON a.id = me.author_id WHERE me.book_id = ?""", (book_id,)):
        add(r["book_id"], 3.0, f"also by {r['name']}")
    for r in conn.execute("""SELECT o.book_id, s.name, (SELECT COUNT(*) FROM book_subjects x WHERE x.subject_id = s.id) AS n
                             FROM book_subjects me JOIN book_subjects o ON o.subject_id = me.subject_id
                             JOIN subjects s ON s.id = me.subject_id WHERE me.book_id = ?""", (book_id,)):
        add(r["book_id"], 1.0 / math.log2(2 + r["n"]) * 2, f"subject: {r['name']}")
    for r in conn.execute("""SELECT o.book_id, me.tag FROM tags me JOIN tags o ON o.tag = me.tag WHERE me.book_id = ?""", (book_id,)):
        add(r["book_id"], 1.0, f"shelved in {r['tag']}")
    if model:
        mine = conn.execute("SELECT vector FROM book_embeddings WHERE book_id = ? AND model = ?", (book_id, model)).fetchone()
        if mine:
            for other, sim in _nearest(conn, model, _unpack(mine["vector"]), limit=limit * 3, exclude={book_id}):
                if sim > 0.5:
                    add(other, 3.0 * (sim - 0.5) / 0.5, f"similar ({sim:.2f})")
    best = sorted(scores, key=lambda b: scores[b], reverse=True)[:limit]
    out = []
    for other in best:
        item = search.summary(conn, other)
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


def _context(conn: sqlite3.Connection, ids: list[int], passages: dict[int, list[dict[str, Any]]] | None = None) -> str:
    lines = []
    for bid in ids:
        book = catalog.get_book(conn, bid)
        if book is None:
            continue
        card = conn.execute("SELECT raw FROM scans WHERE book_id = ? AND source = 'card' ORDER BY id LIMIT 1", (bid,)).fetchone()
        card_bits = ""
        if card:
            c = (json.loads(card["raw"] or "{}").get("card") or {})
            card_bits = "; card: " + ", ".join(f"{k} {c[k]}" for k in ("list_price", "binding", "section") if c.get(k))
            received = [r.get("date") for r in c.get("received") or [] if r.get("date")]
            if received:
                card_bits += f", received {', '.join(received)}"
        lines.append(f"[{bid}] {book_text(book)[:500]}{card_bits}")
        for p in (passages or {}).get(bid, []):
            where = ", ".join(x for x in (f"p. {p['page_label']}" if p.get("page_label") else f"page {p['sequence']}", p.get("chapter")) if x)
            lines.append(f"    from its pages ({where}): \"{p['excerpt']}\"")
    return "\n".join(lines)


def _passages(conn: sqlite3.Connection, ollama: Ollama, question: str, *, k: int = 6) -> list[dict[str, Any]]:
    """Pages inside the books that bear on a question: by meaning where pages are embedded, and by words."""
    found: list[dict[str, Any]] = []
    try:
        found = semantic_inside(conn, ollama, question, limit=k)
    except AIUnavailable:
        pass
    seen = {p["page_row_id"] for p in found}
    hits = booktext.search_inside(conn, question, limit=k, any_word=True)["items"]
    rows = booktext.page_rows(conn, [h["page_row_id"] for h in hits if h["page_row_id"] not in seen])
    for h in hits:
        r = rows.get(h["page_row_id"])
        if r is not None:
            found.append({"book_id": r["book_id"], "title": r["title"], "page_row_id": r["id"], "sequence": r["sequence"],
                          "page_label": r["page_label"], "chapter": r["chapter"], "status": r["status"],
                          "excerpt": booktext.excerpt(r["text"], question, 400)})
    return found


def ask(conn: sqlite3.Connection, ollama: Ollama, question: str, *, k: int = 12) -> dict[str, Any]:
    """Answer a question from the catalog: retrieve by meaning and by words, then let the model answer
    from those books only. Returns the answer and the cited books (only books that were retrieved)."""
    question = question.strip()
    if not question:
        raise ValueError("ask a question")
    ids: list[int] = []
    try:
        for item in semantic_search(conn, ollama, question, limit=k):
            ids.append(int(item["id"]))
    except AIUnavailable:
        pass
    words = " ".join(re.findall(r"\w{3,}", question))
    if words:
        for item in search.search(conn, search.parse(words, limit=k))["items"]:
            if int(item["id"]) not in ids:
                ids.append(int(item["id"]))
    ids = ids[: k + 6]
    by_book: dict[int, list[dict[str, Any]]] = {}
    for p in _passages(conn, ollama, question):
        if len(by_book.setdefault(p["book_id"], [])) < 3:
            by_book[p["book_id"]].append(p)
        if p["book_id"] not in ids:
            ids.append(p["book_id"])
    if not ids:
        return {"answer": "The catalog has nothing that matches that question.", "books": [], "retrieved": 0, "passages": []}
    raw = ollama.chat(ASK_SYSTEM, f"Books:\n{_context(conn, ids, by_book)}\n\nQuestion: {question}", schema=ASK_SCHEMA)
    try:
        reply = json.loads(raw)
    except ValueError:
        reply = {"answer": raw, "book_ids": []}
    cited = [b for b in dict.fromkeys(int(x) for x in reply.get("book_ids") or [] if str(x).lstrip("-").isdigit()) if b in ids]
    for found in re.findall(r"\[(\d+)\]", reply.get("answer") or ""):
        if int(found) in ids and int(found) not in cited:
            cited.append(int(found))
    return {"answer": reply.get("answer") or "", "books": [search.summary(conn, b) for b in cited], "retrieved": len(ids),
            "passages": [p for b in cited for p in by_book.get(b, [])], "model": ollama.chat_model}
