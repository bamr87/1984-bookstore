"""Search: full-text over the catalog (SQLite FTS5) with filters, and a fuzzy fallback for typos.

Query text understands a few prefixes, so the box in the web app and the CLI argument are one
language: ``austen persuasion``, ``author:austen``, ``subject:"science fiction"``, ``tag:signed``,
``isbn:0141439807`` (or just the ISBN), ``in:Fiction/British`` (a location), ``year:1950-1970``,
``status:in_stock``, ``value:5-20``, ``rarity:rare`` (or ``rarity:scarce``, for rare and scarce).

The same search lists the whole catalog for Browse: with no words it matches every book, sorted by
title, author, year, publisher, market value or when it was added, and optionally grouped. A book
with several authors or shelf sections is listed once under each of them, as a shop shelves it.
"""

from __future__ import annotations

import re
import shlex
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from rapidfuzz import fuzz, process

from . import isbn as isbnlib
from .catalog import authors_of
from .text import fold

PREFIXES = ("author", "subject", "tag", "isbn", "in", "year", "status", "collection", "publisher", "value", "rarity")
_AMOUNT = r"\$?(\d+(?:\.\d{1,2})?)"

Sort = Literal["relevance", "title", "author", "year", "publisher", "value", "added", "rarity"]
Order = Literal["asc", "desc"]
Group = Literal["letter", "author", "section", "publisher", "decade", "binding", "value", "rarity"]
Binding = Literal["paperback", "hardcover", "unknown"]
Rarity = Literal["rare", "scarce"]   # scarce: at least scarce
SORTS, GROUPS = get_args(Sort), get_args(Group)
# estimated value bands in cents, both ends included: the value facet and the value grouping
VALUE_BANDS = ((0, 499, "Under $5"), (500, 999, "$5–10"), (1000, 1999, "$10–20"), (2000, 4999, "$20–50"), (5000, None, "$50 and up"))

_FIRST_AUTHOR = ("(SELECT a.sort_name FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
                 "WHERE ba.book_id = b.id ORDER BY ba.position LIMIT 1)")
_MARKET_VALUE = "(SELECT v.value_cents FROM book_values v WHERE v.book_id = b.id AND v.basis != 'similar')"
_PUBLISHER = "NULLIF(TRIM(b.publisher), '')"
_LETTER = "CASE WHEN UPPER(SUBSTR(b.sort_title, 1, 1)) BETWEEN 'A' AND 'Z' THEN UPPER(SUBSTR(b.sort_title, 1, 1)) ELSE '#' END"
_BM25 = "(SELECT bm25(books_fts, 10.0, 4.0, 6.0, 1.0, 2.0, 2.0, 0.5, 8.0) FROM books_fts WHERE rowid = b.id AND books_fts MATCH ?)"
SORT_SQL = {   # ascending; a book without one (no year, no market value) comes last either way
    "title": "b.sort_title COLLATE NOCASE",
    "author": f"{_FIRST_AUTHOR} COLLATE NOCASE",
    "year": "b.published_year",
    "publisher": f"{_PUBLISHER} COLLATE NOCASE",
    "value": _MARKET_VALUE,   # a value borrowed from similar books is no market value
    "added": "b.created_at",
    "rarity": "(SELECT r.score FROM book_rarity r WHERE r.book_id = b.id)",
}
DESCENDING = {"relevance", "value", "added", "rarity"}   # sorts that read best from the top down (relevance: best first, always)


def _band(column: str) -> str:
    """The VALUE_BANDS index a value in cents falls in, or NULL."""
    whens = " ".join(f"WHEN {column} <= {high} THEN {i}" for i, (_, high, _) in enumerate(VALUE_BANDS) if high is not None)
    return f"CASE WHEN {column} IS NULL THEN NULL {whens} ELSE {len(VALUE_BANDS) - 1} END"


@dataclass(frozen=True)
class Grouping:
    key: str                  # SQL: the group a listed row belongs to; NULL is the "none" group, listed last
    order: str                # SQL: how the groups run, ascending
    none: str                 # the label of the NULL group
    join: str = ""            # SQL: what the key needs joined; a join to authors or tags lists a book once per author or tag
    sort: str | None = None   # the sort that runs the same way: then the groups follow its direction


GROUPINGS = {
    "letter": Grouping(_LETTER, _LETTER, "#", sort="title"),
    "author": Grouping("ga.name", "ga.sort_name COLLATE NOCASE", "No author",
                       "LEFT JOIN book_authors gba ON gba.book_id = b.id LEFT JOIN authors ga ON ga.id = gba.author_id", "author"),
    "section": Grouping("gt.tag", "gt.tag", "No section", "LEFT JOIN tags gt ON gt.book_id = b.id"),
    "publisher": Grouping(_PUBLISHER, f"{_PUBLISHER} COLLATE NOCASE", "No publisher", sort="publisher"),
    "decade": Grouping("(b.published_year / 10) * 10", "(b.published_year / 10) * 10", "Undated", sort="year"),
    "binding": Grouping("b.binding", "b.binding", "Binding unknown"),
    "value": Grouping(_band("gv.value_cents"), _band("gv.value_cents"), "Not priced by the market",
                      "LEFT JOIN book_values gv ON gv.book_id = b.id AND gv.basis != 'similar'", "value"),
    "rarity": Grouping("gr.level", "CASE gr.level WHEN 'rare' THEN 0 WHEN 'scarce' THEN 1 END", "No sign of rarity",
                       "LEFT JOIN book_rarity gr ON gr.book_id = b.id"),
}


def _group_label(group: str, key: Any) -> str:
    if key is None:
        return GROUPINGS[group].none
    if group == "decade":
        return f"{key}s"
    if group == "value":
        return VALUE_BANDS[int(key)][2]
    if group == "rarity":
        return str(key).capitalize()
    return str(key)


@dataclass
class Query:
    text: str = ""
    author: str | None = None
    subject: str | None = None
    tag: str | None = None
    isbn: str | None = None
    location: str | None = None
    collection: str | None = None
    publisher: str | None = None
    year_from: int | None = None
    year_to: int | None = None
    value_from: int | None = None   # estimated value, cents
    value_to: int | None = None
    binding: str | None = None      # paperback, hardcover, or unknown (none recorded)
    cover: bool | None = None       # with (True) or without (False) a cover image
    priced: bool | None = None      # valued from market prices (True), or not (False)
    rarity: str | None = None       # rare, or scarce (at least scarce): see rarity.py
    in_stock: bool = False
    sort: str | None = None         # SORTS; default: relevance with words, value with a value filter, else title
    order: str | None = None        # asc or desc; default: desc for value and added, else asc (relevance is best first)
    group: str | None = None        # GROUPS
    limit: int = 25
    offset: int = 0
    terms: list[str] = field(default_factory=list)


def parse(text: str, **filters: Any) -> Query:
    """Split ``text`` into free terms and ``prefix:value`` filters; keyword ``filters`` win."""
    query = Query(**{k: v for k, v in filters.items() if v is not None and k in Query.__dataclass_fields__})
    try:
        tokens = shlex.split(text or "")
    except ValueError:
        tokens = (text or "").split()
    for token in tokens:
        prefix, sep, value = token.partition(":")
        prefix = prefix.lower()
        if sep and prefix in PREFIXES and value:
            if prefix == "year":
                bounds = re.findall(r"\d{4}", value)
                if bounds:
                    query.year_from = query.year_from or int(bounds[0])
                    query.year_to = query.year_to or int(bounds[-1])
            elif prefix == "value":
                # value:20 or value:20- (20 and up), value:-5 (up to 5), value:5-20: books the market priced
                # (a value borrowed from similar books does not count)
                m = re.fullmatch(rf"{_AMOUNT}?(-)?{_AMOUNT}?", value.replace(" ", ""))
                if m and (m.group(1) or m.group(3)):
                    low, high = m.group(1), m.group(3)
                    query.value_from = query.value_from or (round(float(low) * 100) if low else None)
                    query.value_to = query.value_to or (round(float(high) * 100) if high else None)
            elif prefix == "rarity":
                if value.lower() in ("rare", "scarce"):
                    query.rarity = query.rarity or value.lower()
            elif prefix == "status":
                query.in_stock = query.in_stock or value.lower() in {"in_stock", "instock", "stock", "available"}
            elif prefix == "in":
                query.location = query.location or value
            else:
                if getattr(query, prefix) is None:
                    setattr(query, prefix, value)
        else:
            query.terms.append(token)
    if not query.isbn and len(query.terms) == 1 and isbnlib.normalize(query.terms[0]):
        query.isbn = query.terms.pop()
    query.text = " ".join(query.terms)
    return query


def _fts(term_text: str) -> str:
    """Free text as an FTS5 expression: every word must appear (as a prefix), quoted so syntax is inert."""
    words = [w for w in re.findall(r"\w+", fold(term_text)) if w]
    return " AND ".join(f'"{w}"*' for w in words)


def _fts_column(column: str, value: str) -> str:
    words = [w for w in re.findall(r"\w+", fold(value)) if w]
    return " AND ".join(f'{column} : "{w}"*' for w in words)


def _where(query: Query) -> tuple[str, list[Any], str]:
    """The query's filters as a WHERE clause over ``books b``, its parameters, and the FTS5 expression."""
    clauses: list[str] = []
    params: list[Any] = []
    match_parts = []
    if query.text:
        match_parts.append(_fts(query.text))
    if query.author:
        match_parts.append(_fts_column("authors", query.author))
    if query.subject:
        match_parts.append(_fts_column("subjects", query.subject))
    if query.publisher:
        match_parts.append(_fts_column("publisher", query.publisher))
    match = " AND ".join(p for p in match_parts if p)
    if match:
        clauses.append("b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH ?)")
        params.append(match)
    if query.isbn:
        isbn13 = isbnlib.normalize(query.isbn)
        # a book's own ISBN, or one of the editions its inventory card points to
        clauses.append("(b.isbn13 = ? OR b.id IN (SELECT book_id FROM book_editions WHERE isbn13 = ?))")
        params += [isbn13 or query.isbn, isbn13 or query.isbn]
    if query.tag:
        clauses.append("b.id IN (SELECT book_id FROM tags WHERE tag = ?)")
        params.append(query.tag.lower())
    if query.collection:
        clauses.append("b.id IN (SELECT cb.book_id FROM collection_books cb JOIN collections c ON c.id = cb.collection_id WHERE c.name = ?)")
        params.append(query.collection)
    if query.location:
        path = query.location.strip("/")
        clauses.append("""b.id IN (SELECT c.book_id FROM copies c JOIN locations l ON l.id = c.location_id
                          WHERE c.status IN ('in_stock','reserved') AND (l.path = ? OR l.path LIKE ?))""")
        params += [path, path + "/%"]
    if query.year_from:
        clauses.append("b.published_year >= ?")
        params.append(query.year_from)
    if query.year_to:
        clauses.append("b.published_year <= ?")
        params.append(query.year_to)
    if query.in_stock:
        clauses.append("EXISTS (SELECT 1 FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock')")
    if query.value_from is not None:
        clauses.append("b.id IN (SELECT book_id FROM book_values WHERE value_cents >= ? AND basis != 'similar')")
        params.append(query.value_from)
    if query.value_to is not None:
        clauses.append("b.id IN (SELECT book_id FROM book_values WHERE value_cents <= ? AND basis != 'similar')")
        params.append(query.value_to)
    if query.binding:
        if query.binding == "unknown":
            clauses.append("b.binding IS NULL")
        else:
            clauses.append("b.binding = ?")
            params.append(query.binding)
    if query.cover is not None:
        clauses.append(f"COALESCE(b.cover_url, '') {'!=' if query.cover else '='} ''")
    if query.priced is not None:
        clauses.append(f"b.id {'' if query.priced else 'NOT '}IN (SELECT book_id FROM book_values WHERE basis != 'similar')")
    if query.rarity:
        levels = "('rare')" if query.rarity == "rare" else "('rare', 'scarce')"
        clauses.append(f"b.id IN (SELECT book_id FROM book_rarity WHERE level IN {levels})")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params, match


def search(conn: sqlite3.Connection, query: Query | str) -> dict[str, Any]:
    """Books matching the query, a page at a time, sorted and optionally grouped. ``total`` counts the
    listed rows (a book grouped under two authors is listed twice), ``books`` the distinct books; the
    first page of a grouped search also carries every group with its count."""
    if isinstance(query, str):
        query = parse(query)
    where, params, match = _where(query)
    valued = query.value_from is not None or query.value_to is not None
    sort = query.sort or ("relevance" if match else "value" if valued else "title")
    if sort == "relevance" and not match:
        sort = "title"
    desc = (query.order or ("desc" if sort in DESCENDING else "asc")) == "desc"
    grouping = GROUPINGS.get(query.group or "")
    join = grouping.join if grouping else ""
    order: list[str] = []
    order_params: list[Any] = []
    group_desc = bool(grouping and grouping.sort == sort and desc)
    if grouping:
        order += [f"({grouping.order}) IS NULL", f"{grouping.order} {'DESC' if group_desc else 'ASC'}", grouping.key]
    if sort == "relevance":
        order.append(_BM25)   # best first, whatever the order
        order_params.append(match)
    else:
        order += [f"({SORT_SQL[sort]}) IS NULL", f"{SORT_SQL[sort]} {'DESC' if desc else 'ASC'}"]
    order += ["b.sort_title COLLATE NOCASE", "b.id"]
    groups = None
    try:
        total, books = conn.execute(f"SELECT COUNT(*), COUNT(DISTINCT b.id) FROM books b {join} {where}", params).fetchone()
        rows = conn.execute(
            f"SELECT b.id, {grouping.key if grouping else 'NULL'} AS grp FROM books b {join} {where} "
            f"ORDER BY {', '.join(order)} LIMIT ? OFFSET ?",
            (*params, *order_params, query.limit, query.offset),
        ).fetchall()
        if grouping and query.offset == 0:
            groups = [{"value": None if r["grp"] is None else str(r["grp"]), "label": _group_label(query.group or "", r["grp"]), "books": r["n"]}
                      for r in conn.execute(
                          f"SELECT {grouping.key} AS grp, COUNT(*) AS n FROM books b {join} {where} GROUP BY grp "
                          f"ORDER BY MIN({grouping.order}) IS NULL, MIN({grouping.order}) {'DESC' if group_desc else 'ASC'}, grp", params)]
    except sqlite3.OperationalError:
        total, books, rows = 0, 0, []
    fuzzy = False
    listed: list[tuple[int, Any]] = [(r["id"], r["grp"]) for r in rows]
    if total == 0 and query.text and not (query.isbn or query.tag or query.location or query.collection):
        listed = [(i, None) for i in _fuzzy(conn, query.text, query.limit)]
        total = books = len(listed)
        fuzzy, groups = bool(listed), None
    items = []
    for book_id, key in listed:
        item = summary(conn, book_id)
        if grouping and not fuzzy:
            item["group"] = None if key is None else str(key)
            item["group_label"] = _group_label(query.group or "", key)
        items.append(item)
    return {"total": total, "books": books, "fuzzy": fuzzy, "items": items, "query": _describe(query),
            "sort": sort, "order": "desc" if desc else "asc", "group": query.group if grouping else None, "groups": groups}


def _fuzzy(conn: sqlite3.Connection, text: str, limit: int) -> list[int]:
    """Typos and misreadings ("Fride & prejudice"): the closest titles and authors."""
    choices: dict[int, str] = {}
    for row in conn.execute("SELECT id, title FROM books"):
        choices[row["id"]] = fold(f"{row['title']} {' '.join(authors_of(conn, row['id']))}")
    hits = process.extract(fold(text), choices, scorer=fuzz.token_set_ratio, limit=limit, score_cutoff=72)
    return [key for _, _, key in hits]


def summary(conn: sqlite3.Connection, book_id: int) -> dict[str, Any]:
    row = conn.execute(
        """SELECT b.id, b.title, b.subtitle, b.isbn13, b.published_year, b.publisher, b.binding, b.cover_url, b.verified,
                  (SELECT COUNT(*) FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock') AS in_stock,
                  (SELECT MIN(price_cents) FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock') AS price_from,
                  (SELECT GROUP_CONCAT(DISTINCT l.path) FROM copies c JOIN locations l ON l.id = c.location_id
                     WHERE c.book_id = b.id AND c.status IN ('in_stock','reserved')) AS locations,
                  (SELECT COUNT(*) FROM scans s WHERE s.book_id = b.id AND s.source = 'card') AS cards,
                  (SELECT e.isbn13 FROM book_editions e WHERE e.book_id = b.id AND (e.confirmed = 1 OR e.probable = 1)
                     ORDER BY e.confirmed DESC, e.rank LIMIT 1) AS edition_isbn,
                  v.value_cents, v.basis AS value_basis, v.confidence AS value_confidence, v.base_cents, v.total_cents,
                  r.level AS rarity, r.score AS rarity_score
           FROM books b LEFT JOIN book_values v ON v.book_id = b.id LEFT JOIN book_rarity r ON r.book_id = b.id WHERE b.id = ?""",
        (book_id,),
    ).fetchone()
    item = dict(row)
    item["verified"] = bool(item["verified"])
    item["authors"] = authors_of(conn, book_id)
    item["locations"] = sorted((item["locations"] or "").split(",")) if item["locations"] else []
    item["tags"] = [r["tag"] for r in conn.execute("SELECT tag FROM tags WHERE book_id = ? ORDER BY tag", (book_id,))]
    return item


def _describe(query: Query) -> dict[str, Any]:
    """The filters in force (a False ``cover`` or ``priced`` is one; a False ``in_stock`` is not)."""
    return {k: v for k, v in query.__dict__.items()
            if k not in ("limit", "offset", "terms", "sort", "order", "group") and v is not None and v != "" and v != []
            and not (k == "in_stock" and not v)}


def facets(conn: sqlite3.Connection, query: Query | None = None, *, limit: int = 60) -> dict[str, Any]:
    """What the catalog can be browsed by, each value with its number of books, counted among the books
    the query's filters leave (all of them with no query): the shelf sections (tags), subjects, authors,
    publishers, decades of first publication, collections, bindings and market-value bands, and how
    many are in stock, have a cover, and were priced by the market."""
    where, params, _ = _where(query) if query is not None else ("", [], "")

    def scope(column: str) -> tuple[str, list[Any]]:
        return (f"{column} IN (SELECT b.id FROM books b {where})", list(params)) if where else ("1", [])

    def rows(sql: str, column: str, *tail: Any) -> list[dict[str, Any]]:
        cond, scoped = scope(column)
        return [dict(r) for r in conn.execute(sql.format(scope=cond), (*scoped, *tail))]

    cond, scoped = scope("x.id")
    bands = {r[0]: r[1] for r in conn.execute(
        f"SELECT {_band('v.value_cents')} AS band, COUNT(*) FROM books x "
        f"LEFT JOIN book_values v ON v.book_id = x.id AND v.basis != 'similar' WHERE {cond} GROUP BY band", scoped)}
    flags = conn.execute(
        f"""SELECT COUNT(*) AS books,
                   COALESCE(SUM(EXISTS (SELECT 1 FROM copies c WHERE c.book_id = x.id AND c.status = 'in_stock')), 0) AS in_stock,
                   COALESCE(SUM(COALESCE(x.cover_url, '') != ''), 0) AS with_cover,
                   COALESCE(SUM(r.level = 'rare'), 0) AS rare, COALESCE(SUM(r.level IN ('rare', 'scarce')), 0) AS scarce
            FROM books x LEFT JOIN book_rarity r ON r.book_id = x.id WHERE {cond}""", scoped).fetchone()
    priced = sum(n for band, n in bands.items() if band is not None)
    return {
        "sections": rows("SELECT tag AS value, COUNT(*) AS books FROM tags WHERE {scope} GROUP BY tag ORDER BY books DESC, tag LIMIT ?",
                         "book_id", limit),
        "subjects": rows("SELECT s.name AS value, COUNT(*) AS books FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id "
                         "WHERE {scope} GROUP BY s.id ORDER BY books DESC, s.name LIMIT ?", "bs.book_id", limit),
        "authors": rows("SELECT a.name AS value, COUNT(*) AS books FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
                        "WHERE {scope} GROUP BY a.id ORDER BY books DESC, a.sort_name LIMIT ?", "ba.book_id", limit),
        "publishers": rows("SELECT publisher AS value, COUNT(*) AS books FROM books x WHERE publisher IS NOT NULL AND publisher != '' "
                           "AND {scope} GROUP BY publisher COLLATE NOCASE ORDER BY books DESC, publisher LIMIT ?", "x.id", limit),
        "decades": rows("SELECT (published_year / 10) * 10 AS value, COUNT(*) AS books FROM books x WHERE published_year IS NOT NULL "
                        "AND {scope} GROUP BY value ORDER BY value", "x.id"),
        "collections": rows("SELECT c.name AS value, COUNT(cb.book_id) AS books FROM collections c "
                            "LEFT JOIN collection_books cb ON cb.collection_id = c.id AND {scope} GROUP BY c.id ORDER BY c.name", "cb.book_id"),
        "bindings": rows("SELECT COALESCE(binding, 'unknown') AS value, COUNT(*) AS books FROM books x WHERE {scope} "
                         "GROUP BY value ORDER BY books DESC", "x.id"),
        "values": [{"label": label, "value_from": low, "value_to": high, "books": bands[i]}
                   for i, (low, high, label) in enumerate(VALUE_BANDS) if bands.get(i)],
        "show": {"books": flags["books"], "in_stock": flags["in_stock"], "with_cover": flags["with_cover"],
                 "without_cover": flags["books"] - flags["with_cover"], "priced": priced, "unpriced": flags["books"] - priced,
                 "rare": flags["rare"], "scarce": flags["scarce"]},
    }
