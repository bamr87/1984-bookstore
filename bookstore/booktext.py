"""Text from inside the books: pages scanned with ocrmd, their chapters, and what the copyright page says.

[ocrmd](https://github.com/bamr87/ocrmd) reads every page of a book twice, once by local OCR and once
by a vision model, and diffs the two readings into a Markdown page. Where they disagree it keeps both
(``==[model reading]==[^ocrmd-n]`` with a footnote) and never resolves a digit on its own. bookstore
takes that work as it is, without importing ocrmd:

- a whole book from ocrmd's exports: ``ocrmd export --format json`` (one object: the document's
  catalogue entry and every page) or ``--format jsonl`` (one page per line);
- one page at a time through ocrmd's destination contract (``ocrmd send``, or the Send button), at
  ``GET``/``POST /api/v1/integrations/ocrmd``.

Each page keeps ocrmd's Markdown (``markdown``) and gets a plain version (``text``: a disagreement is
read as the model's reading, the footnotes go) for search and embeddings. Chapters are runs of pages
under one chapter heading, which ocrmd's model pass reads and ``ocrmd build`` carries forward.

The copyright page is evidence for the edition, never a fact by itself. An ISBN printed there counts
only from a page where OCR and the model agreed on its digits (a disputed digit sits inside a
disagreement mark, and marked text is ignored). It ranks the matching edition up, and a person
confirms it before it becomes the book's ISBN (see ``enrich.editions``).

The text belongs to the books' publishers: it is kept for the shop's own finding and answering, not
exported or published. The CSV exports and the graph carry chapter titles and page counts, not text.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import catalog, search
from . import isbn as isbnlib
from .db import dumps, loads, log_event, now, transaction
from .text import fold, name_similarity, similarity, squash

SOURCE = "ocrmd"
FLAG = re.compile(r"==\[(.*?)\]==\[\^ocrmd-\d+\]", re.S)
NOTE = re.compile(r"^\[\^ocrmd-\d+\]:.*$\n?", re.M)
FIGURE = re.compile(r"!\[[^\]]*\]\([^)]*\)")             # ocrmd's reference to a figure's crop: not text
MARKUP = re.compile(r"^#{1,6}[ \t]+|\*\*", re.M)          # heading and bold marks: Markdown, not words
TRUSTED = ("verified", "reviewed", "flagged")       # both readings agreed on everything left unmarked
UNREADABLE = ("illegible", "suspect", "blank")
MAX_PAGES_READ = 20
FRONT_MATTER = "Front matter"
SNIPPET_OPEN, SNIPPET_CLOSE = "\u0002", "\u0003"     # around matched words in a snippet; the UI turns them into <mark>


class BookTextError(ValueError):
    """An export that is not ocrmd's, or a document that cannot be tied to one book."""

    def __init__(self, message: str, candidates: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.candidates = candidates or []


# ---------------------------------------------------------------- ocrmd's Markdown

def plain(markdown: str | None) -> str:
    """The page as plain text: a disagreement read as the model's reading; its footnote, figure references,
    heading marks and bold marks dropped."""
    if not markdown:
        return ""
    text = MARKUP.sub("", FIGURE.sub("", NOTE.sub("", FLAG.sub(lambda m: m.group(1), markdown))))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def undisputed(markdown: str | None) -> str:
    """Only what both readings agreed on: every disagreement mark becomes a gap."""
    if not markdown:
        return ""
    return NOTE.sub("", FLAG.sub(" … ", markdown))


def unresolved(markdown: str | None) -> int:
    return len(FLAG.findall(markdown or ""))


# ---------------------------------------------------------------- reading an export

@dataclass
class Document:
    slug: str
    meta: dict[str, Any] = field(default_factory=dict)
    pages: list[dict[str, Any]] = field(default_factory=list)


def page_record(sequence: Any, *, page_id: Any, label: Any, status: Any, context: dict[str, Any] | None,
          agreement: Any, kind: Any, markdown: Any) -> dict[str, Any]:
    try:
        seq = int(sequence)
    except (TypeError, ValueError) as exc:
        raise BookTextError(f"a page without a sequence number: {sequence!r}") from exc
    context = context if isinstance(context, dict) else {}
    body = markdown if isinstance(markdown, str) else ""

    def short(value: Any, limit: int = 300) -> str | None:
        text = squash(str(value)) if value not in (None, "") else ""
        return text[:limit] or None

    try:
        agree = round(float(agreement), 4) if agreement is not None else None
    except (TypeError, ValueError):
        agree = None
    return {"sequence": seq, "page_id": short(page_id, 80), "page_label": short(label, 20),
            "chapter": short(context.get("chapter")), "section": short(context.get("section")),
            "status": short(status, 20) or "unverified", "agreement": agree, "kind": short(kind, 20),
            "markdown": body, "text": plain(body), "unresolved": unresolved(body)}


def from_json(data: Any) -> Document:
    """ocrmd's ``--format json`` export: ``{"ocrmd": 1, "document", "meta", "pages": [{id, sequence,
    page_label, status, frontmatter, body, …}]}``."""
    if not isinstance(data, dict) or data.get("ocrmd") != 1 or not isinstance(data.get("pages"), list):
        raise BookTextError("not an ocrmd document export (want the file `ocrmd export --format json` writes)")
    slug = str(data.get("document") or "").strip()
    if not slug:
        raise BookTextError("the export does not name its document")
    pages = []
    for row in data["pages"]:
        if not isinstance(row, dict):
            continue
        fm = row.get("frontmatter") if isinstance(row.get("frontmatter"), dict) else {}
        ver = fm.get("verification") if isinstance(fm.get("verification"), dict) else {}
        pages.append(page_record(row.get("sequence"), page_id=row.get("id"), label=fm.get("page_label") or row.get("page_label"),
                           status=ver.get("status") or row.get("status"), context=fm.get("context"),
                           agreement=ver.get("agreement"), kind=fm.get("kind"), markdown=row.get("body")))
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return Document(slug, meta, _ordered(pages))


def from_jsonl(lines: list[str]) -> Document:
    """ocrmd's ``--format jsonl`` export: one page per line (``document``, ``sequence``, ``page_id``,
    ``page_label``, ``status``, ``context``, ``text``, ``verification``…). It carries no catalogue entry."""
    pages, slugs = [], set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise BookTextError(f"line {n} is not JSON") from exc
        if not isinstance(row, dict) or "sequence" not in row or "text" not in row or not row.get("document"):
            raise BookTextError(f"line {n} is not an ocrmd page (want the file `ocrmd export --format jsonl` writes)")
        slugs.add(str(row["document"]))
        ver = row.get("verification") if isinstance(row.get("verification"), dict) else {}
        pages.append(page_record(row["sequence"], page_id=row.get("page_id"), label=row.get("page_label"), status=row.get("status"),
                           context=row.get("context"), agreement=ver.get("agreement"), kind=row.get("kind"),
                           markdown=row.get("text")))
    if len(slugs) != 1:
        raise BookTextError("a jsonl export holds one document; this one holds " + (", ".join(sorted(slugs)) or "none"))
    return Document(slugs.pop(), {}, _ordered(pages))


def _ordered(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_seq = {p["sequence"]: p for p in pages}          # a sequence given twice: the later one wins
    return [by_seq[s] for s in sorted(by_seq)]


def read_export(path: Path) -> Document:
    """An export file, or a folder holding one (``<root>/export/<slug>/``; the JSON one is preferred)."""
    path = Path(path).expanduser()
    if path.is_dir():
        found = sorted(path.glob("*.json")) or sorted(path.glob("*.jsonl"))
        if len(found) != 1:
            raise BookTextError(f"{path} holds {len(found)} ocrmd exports; name the file")
        path = found[0]
    if not path.is_file():
        raise BookTextError(f"no such file: {path}")
    raw = path.read_text(encoding="utf-8")
    return parse_export(raw, path.name)


def parse_export(raw: str, name: str = "") -> Document:
    """Either export, told apart by the file name or, without one, by whether it is one JSON value."""
    if name.endswith(".jsonl"):
        return from_jsonl(raw.splitlines())
    try:
        data = json.loads(raw)
    except ValueError as exc:
        if name.endswith(".json"):
            raise BookTextError("not JSON: want the file `ocrmd export --format json` writes") from exc
        return from_jsonl(raw.splitlines())
    return from_json(data)


def export_path(root: Path, slug: str) -> Path:
    """Where ``ocrmd export`` puts a document's export under ocrmd's root."""
    folder = Path(root).expanduser() / "export" / slug
    for ext in ("json", "jsonl"):
        candidate = folder / f"{slug}.{ext}"
        if candidate.is_file():
            return candidate
    raise BookTextError(f"no export of {slug!r} under {folder}: run `ocrmd export --doc {slug} --format json` first")


# ---------------------------------------------------------------- chapters and the copyright page

def chapters(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Runs of pages under one chapter heading, carried forward across pages with none; the pages
    before the first heading are the front matter."""
    out: list[dict[str, Any]] = []
    current: str | None = None
    for p in pages:
        title = p.get("chapter") or current
        current = title
        name = title or FRONT_MATTER
        words = len(p.get("text", "").split())
        if out and out[-1]["title"] == name:
            run = out[-1]
            run.update(last_sequence=p["sequence"], last_label=p.get("page_label") or run["last_label"],
                       pages=run["pages"] + 1, words=run["words"] + words)
        else:
            out.append({"ordinal": len(out), "title": name, "first_sequence": p["sequence"], "last_sequence": p["sequence"],
                        "first_label": p.get("page_label"), "last_label": p.get("page_label"), "pages": 1, "words": words})
    return out


_COPYRIGHT_SIGNS = (r"©|\(c\)\s*\d{4}|copyright", r"all rights reserved", r"\bisbn\b", r"library of congress",
                    r"printed in\b|manufactured in\b", r"first (?:published|printing|edition)", r"cataloging.in.publication|\bcip\b")
_CONTENTS = re.compile(r"^\s*(?:#+\s*)?(?:table of )?contents\b", re.I | re.M)
_YEAR_AFTER_COPYRIGHT = re.compile(r"(?:©|\(c\)|copyright)\D{0,25}?((?:1[5-9]|20)\d{2}(?:\s*(?:,|and|&)\s*(?:1[5-9]|20)\d{2})*)", re.I)
_EDITION = re.compile(r"\b(?:first|second|third|fourth|fifth|sixth|\d+(?:st|nd|rd|th)|revised|new|enlarged|expanded|"
                      r"paperback|american|british|book club)\s+(?:edition|printing|impression)\b[^\n]{0,80}", re.I)
_LCCN = re.compile(r"(?:library of congress catalog(?:ing)?\s+card\s+(?:number|no\.?)|lccn|library of congress control number)"
                   r"[:.\s]*([0-9]{2,4}\s*[-–]\s*[0-9]{1,8}|[0-9]{8,10})", re.I)
_PRINTED_IN = re.compile(r"(?i:printed|manufactured) in (?:the )?([A-Z][A-Za-z .]{2,40}?)(?=\s+by\b|[.,;\n]|$)")
_QUALIFIER = re.compile(r"\b(pbk|paper(?:back|bound)?|cloth|hard(?:cover|back)?|hc|library binding|alk\. paper|e-?book)\b", re.I)


def page_role(text: str) -> str | None:
    t = text.lower()
    if sum(bool(re.search(sign, t)) for sign in _COPYRIGHT_SIGNS) >= 2:
        return "copyright"
    if _CONTENTS.search(text[:200]):
        return "contents"
    return None


def _printing_line(text: str) -> int | None:
    """The printer's key ("10 9 8 7 6 5 4 3 2 1"): the lowest number left is the printing."""
    for line in text.splitlines():
        tokens = line.replace(",", " ").split()
        if len(tokens) >= 5 and all(t.isdigit() and 0 < int(t) <= 100 for t in tokens):
            nums = [int(t) for t in tokens]
            if len(set(nums)) == len(nums):
                return min(nums)
    return None


def copyright_facts(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """What the copyright pages print: ISBNs (only digits both readings agreed on, from a page they
    checked), copyright years, edition and printing statements, the printer's key, LCCN, where printed."""
    facts: dict[str, Any] = {"pages": [], "isbns": [], "unchecked_isbns": [], "copyright_years": [], "editions": [],
                             "printing": None, "lccn": None, "printed_in": None}
    for p in pages:
        if p.get("role") != "copyright":
            continue
        facts["pages"].append({"sequence": p["sequence"], "page_label": p.get("page_label"), "status": p["status"]})
        agreed = undisputed(p.get("markdown") or p.get("text"))
        text = p.get("text") or ""
        trusted = p["status"] in TRUSTED
        for line in agreed.splitlines():
            for isbn13 in isbnlib.find_isbns(line):
                qualifier = _QUALIFIER.search(line)
                entry = {"isbn13": isbn13, "sequence": p["sequence"], "qualifier": qualifier.group(1).lower() if qualifier else None}
                bucket = facts["isbns"] if trusted else facts["unchecked_isbns"]
                if all(e["isbn13"] != isbn13 for e in bucket):
                    bucket.append(entry)
        for m in _YEAR_AFTER_COPYRIGHT.finditer(agreed):
            for year in re.findall(r"\d{4}", m.group(1)):
                if int(year) not in facts["copyright_years"]:
                    facts["copyright_years"].append(int(year))
        for m in _EDITION.finditer(text):
            statement = squash(m.group(0)).rstrip(".,;")
            if statement and statement not in facts["editions"] and len(facts["editions"]) < 4:
                facts["editions"].append(statement)
        facts["printing"] = facts["printing"] or _printing_line(agreed)
        lccn = _LCCN.search(agreed)
        facts["lccn"] = facts["lccn"] or (re.sub(r"\s", "", lccn.group(1)) if lccn else None)
        where = _PRINTED_IN.search(text)
        facts["printed_in"] = facts["printed_in"] or (squash(where.group(1)) if where else None)
    facts["copyright_years"].sort()
    return facts


def evidence(conn: sqlite3.Connection, book_id: int) -> tuple[set[str], str]:
    """For edition ranking: the ISBNs printed in this copy (agreed digits only) and its copyright pages' text."""
    isbns: set[str] = set()
    texts: list[str] = []
    for row in conn.execute("SELECT facts FROM book_texts WHERE book_id = ?", (book_id,)):
        isbns.update(e["isbn13"] for e in loads(row["facts"], {}).get("isbns", []))
    for row in conn.execute("""SELECT p.text FROM book_pages p JOIN book_texts t ON t.id = p.text_id
                               WHERE t.book_id = ? AND p.role = 'copyright' AND p.status IN ('verified','reviewed','flagged')""",
                            (book_id,)):
        texts.append(row["text"])
    return isbns, "\n".join(texts)


# ---------------------------------------------------------------- tying a document to a book

def resolve_book(conn: sqlite3.Connection, doc: Document, *, book_id: int | None = None, isbn: str | None = None) -> int:
    """The book a scanned document is: named outright, through an ISBN, through an earlier import of
    the same document, or by a title and author close enough that there is no doubt."""
    if book_id is not None:
        if catalog.get_book(conn, int(book_id)) is None:
            raise BookTextError(f"no book {book_id}")
        return int(book_id)
    if isbn and not isbnlib.to_isbn13(str(isbn)):
        raise BookTextError(f"{isbn!r} is not a valid ISBN")
    for value in (isbn, doc.meta.get("isbn")):
        isbn13 = isbnlib.to_isbn13(str(value)) if value else None
        if isbn13:
            row = conn.execute("""SELECT id FROM books WHERE isbn13 = ?
                                  UNION SELECT book_id FROM book_editions WHERE isbn13 = ? AND (confirmed = 1 OR probable = 1)
                                  LIMIT 2""", (isbn13, isbn13)).fetchall()
            if len(row) == 1:
                return int(row[0][0])
    linked = conn.execute("SELECT book_id FROM book_texts WHERE source = ? AND document = ?", (SOURCE, doc.slug)).fetchone()
    if linked:
        return int(linked["book_id"])
    title = doc.meta.get("title")
    if not title:
        raise BookTextError(f"say which book {doc.slug!r} is (a book id or an ISBN): the export names no title")
    authors = doc.meta.get("author") or []
    author = authors[0] if isinstance(authors, list) and authors else (authors if isinstance(authors, str) else "")
    found = search.search(conn, search.parse(" ".join(re.findall(r"\w+", fold(title))[:8]), limit=8))["items"]
    scored = []
    for item in found:
        score = similarity(title, item["title"])
        if author and item["authors"]:
            score = 0.7 * score + 0.3 * name_similarity(author, item["authors"][0])
        scored.append((round(score, 3), item))
    scored.sort(key=lambda s: s[0], reverse=True)
    if scored and scored[0][0] >= 0.9 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.05):
        return int(scored[0][1]["id"])
    raise BookTextError(f"which book is {doc.slug!r} ({title})? name it with a book id or an ISBN",
                        [{"id": item["id"], "title": item["title"], "authors": item["authors"], "score": score} for score, item in scored[:5]])


# ---------------------------------------------------------------- storing

def _recompute(conn: sqlite3.Connection, text_id: int) -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute("SELECT * FROM book_pages WHERE text_id = ? ORDER BY sequence", (text_id,))]
    for r in rows:
        role = page_role(r["text"]) if r["status"] not in UNREADABLE else None
        if role != r["role"]:
            conn.execute("UPDATE book_pages SET role = ? WHERE id = ?", (role, r["id"]))
            r["role"] = role
    runs = chapters(rows)
    conn.execute("DELETE FROM book_chapters WHERE text_id = ?", (text_id,))
    conn.executemany("""INSERT INTO book_chapters (text_id, ordinal, title, first_sequence, last_sequence, first_label, last_label,
                        pages, words) VALUES (?,?,?,?,?,?,?,?,?)""",
                     [(text_id, c["ordinal"], c["title"], c["first_sequence"], c["last_sequence"], c["first_label"], c["last_label"],
                       c["pages"], c["words"]) for c in runs])
    facts = copyright_facts(rows)
    conn.execute("UPDATE book_texts SET facts = ?, pages = ? WHERE id = ?", (dumps(facts), len(rows), text_id))
    return {"pages": len(rows), "chapters": len([c for c in runs if c["title"] != FRONT_MATTER]), "facts": facts}


def _text_row(conn: sqlite3.Connection, book_id: int, slug: str, meta: dict[str, Any]) -> tuple[int, int | None]:
    row = conn.execute("SELECT id, book_id FROM book_texts WHERE source = ? AND document = ?", (SOURCE, slug)).fetchone()
    if row is None:
        cur = conn.execute("INSERT INTO book_texts (book_id, source, document, meta, imported_at) VALUES (?,?,?,?,?)",
                           (book_id, SOURCE, slug, dumps(meta), now()))
        return int(cur.lastrowid), None
    previous = int(row["book_id"])
    conn.execute("UPDATE book_texts SET book_id = ?, meta = CASE WHEN ? = '{}' THEN meta ELSE ? END, imported_at = ? WHERE id = ?",
                 (book_id, dumps(meta), dumps(meta), now(), row["id"]))
    return int(row["id"]), previous


_PAGE_COLUMNS = ("sequence", "page_id", "page_label", "chapter", "section", "status", "agreement", "unresolved", "markdown", "text")


def attach(conn: sqlite3.Connection, book_id: int, doc: Document) -> dict[str, Any]:
    """Store a whole scanned document as the text of a book, replacing an earlier import of it."""
    if not doc.pages:
        raise BookTextError(f"{doc.slug!r} has no pages")
    with transaction(conn):
        text_id, previous = _text_row(conn, book_id, doc.slug, doc.meta)
        conn.execute("DELETE FROM book_pages WHERE text_id = ?", (text_id,))
        conn.executemany(f"INSERT INTO book_pages (text_id, {', '.join(_PAGE_COLUMNS)}) VALUES (?{', ?' * len(_PAGE_COLUMNS)})",
                         [(text_id, *(p[c] for c in _PAGE_COLUMNS)) for p in doc.pages])
        result = _recompute(conn, text_id)
        log_event(conn, "book.text_imported", book_id=book_id, source=SOURCE, document=doc.slug, pages=result["pages"],
                  chapters=result["chapters"], printed_isbns=[e["isbn13"] for e in result["facts"]["isbns"]],
                  moved_from=previous if previous not in (None, book_id) else None)
    return {"book_id": book_id, "text_id": text_id, "document": doc.slug, "pages": result["pages"], "chapters": result["chapters"],
            "printed_isbns": [e["isbn13"] for e in result["facts"]["isbns"]]}


def add_page(conn: sqlite3.Connection, book_id: int, slug: str, meta: dict[str, Any], page: dict[str, Any]) -> dict[str, Any]:
    """One page sent from ocrmd: added, updated (a better reading of the same page), or already here."""
    with transaction(conn):
        text_id, _ = _text_row(conn, book_id, slug, meta)
        old = conn.execute("SELECT id, page_id, markdown FROM book_pages WHERE text_id = ? AND sequence = ?",
                           (text_id, page["sequence"])).fetchone()
        if old is not None and old["page_id"] == page["page_id"] and old["markdown"] == page["markdown"]:
            return {"book_id": book_id, "text_id": text_id, "sequence": page["sequence"], "status": "unchanged"}
        if old is None:
            conn.execute(f"INSERT INTO book_pages (text_id, {', '.join(_PAGE_COLUMNS)}) VALUES (?{', ?' * len(_PAGE_COLUMNS)})",
                         (text_id, *(page[c] for c in _PAGE_COLUMNS)))
        else:
            conn.execute(f"UPDATE book_pages SET {', '.join(c + ' = ?' for c in _PAGE_COLUMNS)} WHERE id = ?",
                         (*(page[c] for c in _PAGE_COLUMNS), old["id"]))
        result = _recompute(conn, text_id)
        role = conn.execute("SELECT role FROM book_pages WHERE text_id = ? AND sequence = ?", (text_id, page["sequence"])).fetchone()["role"]
        log_event(conn, "book.text_page_received", book_id=book_id, source=SOURCE, document=slug, sequence=page["sequence"],
                  page_id=page["page_id"], role=role)
    return {"book_id": book_id, "text_id": text_id, "sequence": page["sequence"], "status": "added" if old is None else "updated",
            "role": role, "pages": result["pages"], "printed_isbns": [e["isbn13"] for e in result["facts"]["isbns"]]}


def detach(conn: sqlite3.Connection, book_id: int, document: str) -> None:
    with transaction(conn):
        cur = conn.execute("DELETE FROM book_texts WHERE book_id = ? AND source = ? AND document = ?", (book_id, SOURCE, document))
        if not cur.rowcount:
            raise BookTextError(f"book {book_id} has no text from {document!r}")
        log_event(conn, "book.text_removed", book_id=book_id, source=SOURCE, document=document)


# ---------------------------------------------------------------- reading

def contents(conn: sqlite3.Connection, book_id: int) -> dict[str, Any]:
    """What is known from inside a book: each scanned document, its chapters, and its copyright page."""
    documents = []
    for t in conn.execute("SELECT * FROM book_texts WHERE book_id = ? ORDER BY id", (book_id,)).fetchall():
        statuses = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM book_pages WHERE text_id = ? GROUP BY status", (t["id"],))}
        chaps = [dict(c) for c in conn.execute("SELECT * FROM book_chapters WHERE text_id = ? ORDER BY ordinal", (t["id"],))]
        for c in chaps:
            c.pop("text_id", None)
        meta = loads(t["meta"], {})
        documents.append({"text_id": t["id"], "source": t["source"], "document": t["document"], "pages": t["pages"],
                          "imported_at": t["imported_at"], "statuses": statuses, "facts": loads(t["facts"], {}),
                          "title": meta.get("title"), "chapters": chaps})
    return {"book_id": book_id, "documents": documents, "pages": sum(d["pages"] for d in documents)}


def read_pages(conn: sqlite3.Connection, book_id: int, *, start: int | None = None, end: int | None = None,
               chapter: int | None = None, text_id: int | None = None, limit: int = MAX_PAGES_READ) -> dict[str, Any]:
    """A run of a book's pages (by sequence, or one chapter), at most ``MAX_PAGES_READ`` at a time."""
    limit = max(1, min(int(limit), MAX_PAGES_READ))
    texts = [r["id"] for r in conn.execute("SELECT id FROM book_texts WHERE book_id = ? ORDER BY id", (book_id,))]
    if not texts:
        raise BookTextError(f"book {book_id} has no text from inside it")
    tid = text_id if text_id in texts else texts[0]
    if chapter is not None:
        run = conn.execute("SELECT * FROM book_chapters WHERE text_id = ? AND ordinal = ?", (tid, chapter)).fetchone()
        if run is None:
            raise BookTextError(f"book {book_id} has no chapter {chapter}")
        start, end = run["first_sequence"], run["last_sequence"]
    lo = start if start is not None else 0
    hi = end if end is not None else 1 << 30
    rows = conn.execute("""SELECT sequence, page_label, chapter, section, status, unresolved, role, text FROM book_pages
                           WHERE text_id = ? AND sequence BETWEEN ? AND ? ORDER BY sequence LIMIT ?""",
                        (tid, lo, hi, limit + 1)).fetchall()
    items = [dict(r) for r in rows[:limit]]
    return {"book_id": book_id, "text_id": tid, "items": items, "more_from": rows[limit]["sequence"] if len(rows) > limit else None}


def _fts_any(text: str) -> str:
    words = [w for w in re.findall(r"\w+", fold(text)) if len(w) > 2]
    return " OR ".join(f'"{w}"' for w in dict.fromkeys(words))


def search_inside(conn: sqlite3.Connection, text: str, *, book_id: int | None = None, limit: int = 20, offset: int = 0,
                  any_word: bool = False) -> dict[str, Any]:
    """Pages whose text has every word (each as a prefix; ``any_word`` for any of them), best first."""
    match = _fts_any(text) if any_word else search._fts(text)
    if not match:
        return {"items": [], "total": 0, "next_cursor": None}
    where = "book_pages_fts MATCH ?"
    params: list[Any] = [match]
    if book_id is not None:
        where += " AND t.book_id = ?"
        params.append(book_id)
    base = f"""FROM book_pages_fts JOIN book_pages p ON p.id = book_pages_fts.rowid JOIN book_texts t ON t.id = p.text_id
               JOIN books b ON b.id = t.book_id WHERE {where}"""
    total = conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT t.book_id, b.title, p.id AS page_row_id, p.sequence, p.page_label, p.chapter, p.status, p.role,
                   snippet(book_pages_fts, 0, '{SNIPPET_OPEN}', '{SNIPPET_CLOSE}', '…', 24) AS snippet
            {base} ORDER BY bm25(book_pages_fts, 1.0, 2.0) LIMIT ? OFFSET ?""",
        [*params, limit, offset]).fetchall()
    items = [dict(r) for r in rows]
    nxt = offset + len(items)
    return {"items": items, "total": total, "next_cursor": str(nxt) if nxt < total else None}


def page_rows(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {r["id"]: dict(r) for r in conn.execute(
        f"""SELECT p.id, t.book_id, b.title, p.sequence, p.page_label, p.chapter, p.status, p.text
            FROM book_pages p JOIN book_texts t ON t.id = p.text_id JOIN books b ON b.id = t.book_id WHERE p.id IN ({marks})""", ids)}


def excerpt(text: str, words: str = "", size: int = 500) -> str:
    """A window of a page around the first of ``words`` it contains (or its start)."""
    text = squash(text)
    at = 0
    folded = fold(text)
    for w in re.findall(r"\w{4,}", fold(words)):
        hit = folded.find(w)
        if hit >= 0:
            at = max(0, hit - size // 3)
            break
    piece = text[at:at + size]
    return ("…" if at else "") + piece + ("…" if at + size < len(text) else "")
