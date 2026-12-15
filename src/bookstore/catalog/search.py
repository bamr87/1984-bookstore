"""Search: full-text over the catalog (Postgres text search on ``books.search_vector``) with filters, and
a fuzzy fallback for typos.

Query text understands a few prefixes, so the box in the web app and the CLI argument are one
language: ``austen persuasion``, ``author:austen``, ``subject:"science fiction"``, ``tag:signed``,
``isbn:0141439807`` (or just the ISBN), ``in:Fiction/British`` (a location), ``year:1950-1970``,
``status:in_stock``, ``value:5-20``, ``rarity:rare`` (or ``rarity:scarce``, for rare and scarce).

Every word must appear, as a prefix. The text-search language's own syntax (quotes, ``or``, ``-``,
``<->``) is inert in the box: only letters and digits reach the query, so a stray quote never breaks one.

The same search lists the whole catalog for Browse: with no words it matches every book, sorted by
title, author, year, publisher, market value or when it was added, and optionally grouped. A book
with several authors or shelf sections is listed once under each of them, as a shop shelves it.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from django.db import connection, transaction
from rapidfuzz import fuzz

from ..core import isbn as isbnlib
from ..core.text import fold
from .models import BINDINGS
from .services import SEARCH_CONFIG, CatalogError

PREFIXES = ("author", "subject", "tag", "isbn", "in", "year", "status", "collection", "publisher", "value", "rarity")
_AMOUNT = r"\$?(\d+(?:\.\d{1,2})?)"
_WORDS = re.compile(r"[^\W_]+")

Sort = Literal["relevance", "title", "author", "year", "publisher", "value", "added", "rarity"]
Order = Literal["asc", "desc"]
Group = Literal["letter", "author", "section", "publisher", "decade", "binding", "value", "rarity"]
Rarity = Literal["rare", "scarce"]   # scarce: at least scarce
SORTS, ORDERS, GROUPS, RARITIES = get_args(Sort), get_args(Order), get_args(Group), get_args(Rarity)
BINDING_FILTERS = (*BINDINGS, "unknown")   # unknown: none recorded
# estimated value bands in cents, both ends included: the value facet and the value grouping
VALUE_BANDS = ((0, 499, "Under $5"), (500, 999, "$5–10"), (1000, 1999, "$10–20"), (2000, 4999, "$20–50"), (5000, None, "$50 and up"))
# ts_rank's weights for the vector's labels {D, C, B, A}: the description; subjects, tags and publisher;
# the subtitle; the title, authors and ISBNs (as catalog.services.reindex labels them)
RANK_WEIGHTS = [0.05, 0.2, 0.4, 1.0]
FUZZY_SIMILARITY = 0.5   # a word this much like part of a title or a name makes the book a candidate
FUZZY_CANDIDATES = 1000
FUZZY_CUTOFF = 72        # the token-set ratio (0-100) a candidate needs to be listed

_FIRST_AUTHOR = ("(SELECT a.sort_name FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
                 "WHERE ba.book_id = b.id ORDER BY ba.position, ba.id LIMIT 1)")
_MARKET_VALUE = "(SELECT v.value_cents FROM book_values v WHERE v.book_id = b.id AND v.basis <> 'similar')"
_PUBLISHER = "NULLIF(BTRIM(b.publisher), '')"
_INITIAL = "UPPER(LEFT(b.sort_title, 1))"
_LETTER = f"""(CASE WHEN {_INITIAL} COLLATE "C" BETWEEN 'A' AND 'Z' THEN {_INITIAL} ELSE '#' END)"""
SORT_SQL = {   # ascending; a book without one (no year, no market value) comes last either way
    "title": "b.sort_title",
    "author": f"LOWER({_FIRST_AUTHOR})",
    "year": "b.published_year",
    "publisher": f"LOWER({_PUBLISHER})",
    "value": _MARKET_VALUE,   # a value borrowed from similar books is no market value
    "added": "b.created_at",
    "rarity": "(SELECT r.score FROM book_rarity r WHERE r.book_id = b.id)",
}
DESCENDING = {"relevance", "value", "added", "rarity"}   # sorts that read best from the top down (relevance: best first, always)


class SearchError(CatalogError):
    """A search could not be made (an unknown sort or grouping)."""


def _band(column: str) -> str:
    """The VALUE_BANDS index a value in cents falls in, or NULL."""
    whens = " ".join(f"WHEN {column} <= {high} THEN {i}" for i, (_, high, _) in enumerate(VALUE_BANDS) if high is not None)
    return f"(CASE WHEN {column} IS NULL THEN NULL {whens} ELSE {len(VALUE_BANDS) - 1} END)"


@dataclass(frozen=True)
class Grouping:
    key: str                  # SQL: the group a listed row belongs to; NULL is the "none" group, listed last
    order: str                # SQL: how the groups run, ascending
    none: str                 # the label of the NULL group
    join: str = ""            # SQL: what the key needs joined; a join to authors or tags lists a book once per author or tag
    sort: str | None = None   # the sort that runs the same way: then the groups follow its direction


GROUPINGS = {
    "letter": Grouping(_LETTER, _LETTER, "#", sort="title"),
    "author": Grouping("ga.name", "LOWER(ga.sort_name)", "No author",
                       "LEFT JOIN book_authors gba ON gba.book_id = b.id LEFT JOIN authors ga ON ga.id = gba.author_id", "author"),
    "section": Grouping("LOWER(gt.tag)", "LOWER(gt.tag)", "No section", "LEFT JOIN tags gt ON gt.book_id = b.id"),
    "publisher": Grouping(_PUBLISHER, f"LOWER({_PUBLISHER})", "No publisher", sort="publisher"),
    "decade": Grouping("((b.published_year / 10) * 10)", "((b.published_year / 10) * 10)", "Undated", sort="year"),
    "binding": Grouping("b.binding", "b.binding", "Binding unknown"),
    "value": Grouping(_band("gv.value_cents"), _band("gv.value_cents"), "Not priced by the market",
                      "LEFT JOIN book_values gv ON gv.book_id = b.id AND gv.basis <> 'similar'", "value"),
    "rarity": Grouping("gr.level", "(CASE gr.level WHEN 'rare' THEN 0 WHEN 'scarce' THEN 1 END)", "No sign of rarity",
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
    binding: str | None = None      # one of catalog.models.BINDINGS, or unknown (none recorded)
    cover: bool | None = None       # with (True) or without (False) a cover image
    priced: bool | None = None      # valued from market prices (True), or not (False)
    rarity: str | None = None       # rare, or scarce (at least scarce): see market.rarity
    in_stock: bool = False
    sort: str | None = None         # SORTS; default: relevance with words, value with a value filter, else title
    order: str | None = None        # asc or desc; default: desc for value, added and rarity, else asc (relevance is best first)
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
                    if query.value_from is None and low:
                        query.value_from = round(float(low) * 100)
                    if query.value_to is None and high:
                        query.value_to = round(float(high) * 100)
            elif prefix == "rarity":
                if value.lower() in RARITIES:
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


# -- SQL -------------------------------------------------------------------------------------------
def _rows(sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with connection.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _unaccented(texts: list[str]) -> list[str]:
    """``texts`` through the database's ``unaccent``, the function the search vector was built with
    (it reads "ø" as "o" and "ß" as "ss", which folding alone does not)."""
    if not texts:
        return []
    return [r["t"] for r in _rows("SELECT unaccent(t) AS t FROM unnest(%s::text[]) WITH ORDINALITY AS u(t, n) ORDER BY n", [texts])]


def _tsquery(text: str) -> str:
    """Free text as a text-search query: every word must appear, as a prefix. Only letters and digits
    reach it, so whatever else is typed is inert."""
    return " & ".join(f"{w}:*" for w in _WORDS.findall(fold(text)))


def _like(value: str) -> str:
    """``value`` with LIKE's wildcards escaped, to match as typed."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_MATCH = "to_tsquery(%s::regconfig, %s)"
# A word filter on one part of a book (author: subject: publisher:): every word in it, as a prefix.
_PART = {
    "author": ("b.id IN (SELECT ba.book_id FROM book_authors ba JOIN authors a ON a.id = ba.author_id GROUP BY ba.book_id "
               f"HAVING to_tsvector(%s::regconfig, unaccent(string_agg(a.name, ' '))) @@ {_MATCH})"),
    "subject": ("b.id IN (SELECT bs.book_id FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id GROUP BY bs.book_id "
                f"HAVING to_tsvector(%s::regconfig, unaccent(string_agg(s.name, ' '))) @@ {_MATCH})"),
    "publisher": f"to_tsvector(%s::regconfig, unaccent(COALESCE(b.publisher, ''))) @@ {_MATCH}",
}


def _where(query: Query, *, words: bool = True) -> tuple[str, list[Any], str]:
    """The query's filters as a WHERE clause over ``books b``, its parameters, and the text-search query
    its words make (to rank by; empty without words). ``words=False`` leaves the word filters out (the
    text, author:, subject: and publisher:), as the fuzzy fallback needs."""
    clauses: list[str] = []
    params: list[Any] = []
    parts = [(k, getattr(query, k)) for k in ("text", "author", "subject", "publisher") if words and getattr(query, k)]
    match_parts = []
    for (kind, _), value in zip(parts, _unaccented([v for _, v in parts]), strict=True):
        tsquery = _tsquery(value)
        if not tsquery:
            clauses.append("FALSE")   # punctuation only: nothing has those words
            continue
        match_parts.append(tsquery)
        if kind == "text":
            clauses.append(f"b.search_vector @@ {_MATCH}")
            params += [SEARCH_CONFIG, tsquery]
        else:
            clauses.append(_PART[kind])
            params += [SEARCH_CONFIG, SEARCH_CONFIG, tsquery]
    if query.isbn:
        isbn13 = isbnlib.normalize(query.isbn) or query.isbn
        # a book's own ISBN, or one of the editions its inventory card points to
        clauses.append("(b.isbn13 = %s OR b.id IN (SELECT book_id FROM book_editions WHERE isbn13 = %s))")
        params += [isbn13, isbn13]
    if query.tag:
        clauses.append("b.id IN (SELECT book_id FROM tags WHERE LOWER(tag) = LOWER(%s))")
        params.append(query.tag.strip())
    if query.collection:
        clauses.append("b.id IN (SELECT cb.book_id FROM collection_books cb JOIN collections c ON c.id = cb.collection_id "
                       "WHERE LOWER(c.name) = LOWER(%s))")
        params.append(query.collection.strip())
    if query.location:
        place = query.location.strip().strip("/")
        clauses.append("""b.id IN (SELECT c.book_id FROM copies c JOIN locations l ON l.id = c.location_id
                          WHERE c.status IN ('in_stock', 'reserved') AND (LOWER(l.path) = LOWER(%s) OR LOWER(l.path) LIKE LOWER(%s)))""")
        params += [place, _like(place) + "/%"]
    if query.year_from:
        clauses.append("b.published_year >= %s")
        params.append(query.year_from)
    if query.year_to:
        clauses.append("b.published_year <= %s")
        params.append(query.year_to)
    if query.in_stock:
        clauses.append("EXISTS (SELECT 1 FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock')")
    if query.value_from is not None:
        clauses.append("b.id IN (SELECT book_id FROM book_values WHERE value_cents >= %s AND basis <> 'similar')")
        params.append(query.value_from)
    if query.value_to is not None:
        clauses.append("b.id IN (SELECT book_id FROM book_values WHERE value_cents <= %s AND basis <> 'similar')")
        params.append(query.value_to)
    if query.binding:
        if query.binding == "unknown":
            clauses.append("b.binding IS NULL")
        else:
            clauses.append("b.binding = %s")
            params.append(query.binding)
    if query.cover is not None:
        clauses.append(f"COALESCE(b.cover_url, '') {'<>' if query.cover else '='} ''")
    if query.priced is not None:
        clauses.append(f"b.id {'' if query.priced else 'NOT '}IN (SELECT book_id FROM book_values WHERE basis <> 'similar')")
    if query.rarity:
        levels = "('rare')" if query.rarity == "rare" else "('rare', 'scarce')"
        clauses.append(f"b.id IN (SELECT book_id FROM book_rarity WHERE level IN {levels})")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params, " & ".join(match_parts)


# -- searching -------------------------------------------------------------------------------------
def search(query: Query | str) -> dict[str, Any]:
    """Books matching the query, a page at a time, sorted and optionally grouped. ``total`` counts the
    listed rows (a book grouped under two authors is listed twice), ``books`` the distinct books; the
    first page of a grouped search also carries every group with its count."""
    if isinstance(query, str):
        query = parse(query)
    if query.sort and query.sort not in SORTS:
        raise SearchError(f"sort by one of: {', '.join(SORTS)}")
    if query.group and query.group not in GROUPS:
        raise SearchError(f"group by one of: {', '.join(GROUPS)}")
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
        order += [f"{grouping.order} {'DESC' if group_desc else 'ASC'} NULLS LAST", grouping.key]
    if sort == "relevance":
        order.append(f"ts_rank(%s::float4[], b.search_vector, {_MATCH}) DESC")   # best first, whatever the order
        order_params += [RANK_WEIGHTS, SEARCH_CONFIG, match]
    else:
        order.append(f"{SORT_SQL[sort]} {'DESC' if desc else 'ASC'} NULLS LAST")
    order += ["b.sort_title", "b.id"]
    counts = _rows(f"SELECT COUNT(*) AS total, COUNT(DISTINCT b.id) AS books FROM books b {join} {where}", params)[0]
    total, books = counts["total"], counts["books"]
    rows = _rows(f"SELECT b.id, {grouping.key if grouping else 'NULL'} AS grp FROM books b {join} {where} "
                 f"ORDER BY {', '.join(order)} LIMIT %s OFFSET %s", [*params, *order_params, query.limit, query.offset])
    groups = None
    if grouping and query.offset == 0:
        groups = [{"value": None if r["grp"] is None else str(r["grp"]), "label": _group_label(query.group or "", r["grp"]), "books": r["n"]}
                  for r in _rows(f"SELECT {grouping.key} AS grp, COUNT(*) AS n FROM books b {join} {where} GROUP BY 1 "
                                 f"ORDER BY MIN({grouping.order}) {'DESC' if group_desc else 'ASC'} NULLS LAST, grp", params)]
    fuzzy = False
    listed: list[tuple[int, Any]] = [(r["id"], r["grp"]) for r in rows]
    if total == 0 and query.text and not (query.isbn or query.tag or query.location or query.collection):
        listed = [(i, None) for i in _fuzzy(query, query.limit)]
        total = books = len(listed)
        fuzzy, groups = bool(listed), None
    found = {item["id"]: item for item in summaries([book_id for book_id, _ in listed])}
    items = []
    for book_id, key in listed:
        item = dict(found[book_id])
        if grouping and not fuzzy:
            item["group"] = None if key is None else str(key)
            item["group_label"] = _group_label(query.group or "", key)
        items.append(item)
    return {"total": total, "books": books, "fuzzy": fuzzy, "items": items, "query": _describe(query),
            "sort": sort, "order": "desc" if desc else "asc", "group": query.group if grouping else None, "groups": groups}


def _fuzzy(query: Query, limit: int) -> list[int]:
    """Typos and misreadings ("Fride & prejudice"): the closest titles and authors, among the books the
    query's other filters leave. Trigrams find the candidates (a word much like part of a title or a
    name); rapidfuzz ranks them, by the words against the title and authors, or the whole text against the title."""
    text = fold(query.text)
    words = _WORDS.findall(text)
    probes = [w for w in words if len(w) >= 4] or [w for w in words if len(w) >= 3] or ([text] if text else [])
    if not probes:
        return []
    where, params, _ = _where(query, words=False)
    scope = f"AND b.id IN (SELECT b.id FROM books b {where})" if where else ""
    with transaction.atomic(), connection.cursor() as cur:
        # the trigram operators' threshold, for this transaction only
        cur.execute("SELECT set_config('pg_trgm.word_similarity_threshold', %s, true)", [str(FUZZY_SIMILARITY)])
        cur.execute(
            f"""WITH words(w) AS (SELECT unnest(%s::text[])),
                hits AS (SELECT b.id, word_similarity(w, b.title) AS sim FROM books b JOIN words ON w <%% b.title
                         UNION ALL
                         SELECT ba.book_id, word_similarity(w, a.name) FROM authors a JOIN words ON w <%% a.name
                           JOIN book_authors ba ON ba.author_id = a.id)
                SELECT b.id, b.title,
                       (SELECT string_agg(a.name, ' ' ORDER BY ba.position) FROM book_authors ba JOIN authors a ON a.id = ba.author_id
                        WHERE ba.book_id = b.id) AS authors
                FROM hits JOIN books b ON b.id = hits.id WHERE TRUE {scope}
                GROUP BY b.id ORDER BY MAX(hits.sim) DESC, b.id LIMIT %s""",
            [probes, *params, FUZZY_CANDIDATES],
        )
        candidates = cur.fetchall()
    # the words against the title and authors ("virgina wolf waves"), or the whole text against the title ("persuasoin")
    scored = [(max(fuzz.token_set_ratio(text, fold(f"{title} {authors or ''}")), fuzz.ratio(text, fold(title))), rank, book_id)
              for rank, (book_id, title, authors) in enumerate(candidates)]
    scored = sorted((s for s in scored if s[0] >= FUZZY_CUTOFF), key=lambda s: (-s[0], s[1]))
    return [book_id for _, _, book_id in scored[:limit]]


# -- what a listing shows of a book -----------------------------------------------------------------
_SUMMARY = """
SELECT b.id, b.title, b.subtitle, b.isbn13, b.published_year, b.publisher, b.binding, b.cover_url, b.verified,
       (SELECT COUNT(*) FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock') AS in_stock,
       (SELECT MIN(c.price_cents) FROM copies c WHERE c.book_id = b.id AND c.status = 'in_stock') AS price_from,
       (SELECT array_agg(DISTINCT l.path) FROM copies c JOIN locations l ON l.id = c.location_id
          WHERE c.book_id = b.id AND c.status IN ('in_stock', 'reserved')) AS locations,
       (SELECT COUNT(*) FROM scans s WHERE s.book_id = b.id AND s.source = 'card') AS cards,
       (SELECT e.isbn13 FROM book_editions e WHERE e.book_id = b.id AND (e.confirmed OR e.probable)
          ORDER BY e.confirmed DESC, e.rank LIMIT 1) AS edition_isbn,
       v.value_cents, v.basis AS value_basis, v.confidence AS value_confidence, v.base_cents, v.total_cents,
       r.level AS rarity, r.score AS rarity_score
FROM books b LEFT JOIN book_values v ON v.book_id = b.id LEFT JOIN book_rarity r ON r.book_id = b.id
WHERE b.id = ANY(%s)
"""


def summaries(book_ids: list[int]) -> list[dict[str, Any]]:
    """What a listing shows of each book, in the order given (an unknown id is left out): its title,
    authors, stock and shelves, inventory cards, probable edition, market value and signs of rarity."""
    ids = [int(i) for i in book_ids]
    if not ids:
        return []
    rows = {r["id"]: r for r in _rows(_SUMMARY, [ids])}
    authors: dict[int, list[str]] = {}
    for r in _rows("SELECT ba.book_id, a.name FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
                   "WHERE ba.book_id = ANY(%s) ORDER BY ba.book_id, ba.position, ba.id", [ids]):
        authors.setdefault(r["book_id"], []).append(r["name"])
    tags: dict[int, list[str]] = {}
    for r in _rows("SELECT book_id, tag FROM tags WHERE book_id = ANY(%s)", [ids]):
        tags.setdefault(r["book_id"], []).append(r["tag"])
    out = []
    for book_id in ids:
        if book_id not in rows:
            continue
        item = dict(rows[book_id])
        item["verified"] = bool(item["verified"])
        item["authors"] = authors.get(book_id, [])
        item["locations"] = sorted(item["locations"] or [])
        item["tags"] = sorted(tags.get(book_id, []), key=lambda t: (t.lower(), t))
        out.append(item)
    return out


def summary(book_id: int) -> dict[str, Any]:
    """What a listing shows of one book."""
    found = summaries([book_id])
    if not found:
        raise CatalogError(f"no book {book_id}")
    return found[0]


def _describe(query: Query) -> dict[str, Any]:
    """The filters in force (a False ``cover`` or ``priced`` is one; a False ``in_stock`` is not)."""
    return {k: v for k, v in query.__dict__.items()
            if k not in ("limit", "offset", "terms", "sort", "order", "group") and v is not None and v != "" and v != []
            and not (k == "in_stock" and not v)}


# -- browse ----------------------------------------------------------------------------------------
def facets(query: Query | None = None, *, limit: int = 60) -> dict[str, Any]:
    """What the catalog can be browsed by, each value with its number of books, counted among the books
    the query's filters leave (all of them with no query): the shelf sections (tags), subjects, authors,
    publishers, decades of first publication, collections, bindings and market-value bands, and how
    many are in stock, have a cover, were priced by the market and read rare."""
    where, params, _ = _where(query) if query is not None else ("", [], "")

    def scope(column: str) -> tuple[str, list[Any]]:
        return (f"{column} IN (SELECT b.id FROM books b {where})", list(params)) if where else ("TRUE", [])

    def rows(sql: str, column: str, *tail: Any) -> list[dict[str, Any]]:
        cond, scoped = scope(column)
        return _rows(sql.format(scope=cond), [*scoped, *tail])

    cond, scoped = scope("x.id")
    bands = {r["band"]: r["n"] for r in _rows(
        f"SELECT {_band('v.value_cents')} AS band, COUNT(*) AS n FROM books x "
        f"LEFT JOIN book_values v ON v.book_id = x.id AND v.basis <> 'similar' WHERE {cond} GROUP BY 1", scoped)}
    flags = _rows(
        f"""SELECT COUNT(*) AS books,
                   COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM copies c WHERE c.book_id = x.id AND c.status = 'in_stock')) AS in_stock,
                   COUNT(*) FILTER (WHERE COALESCE(x.cover_url, '') <> '') AS with_cover,
                   COUNT(*) FILTER (WHERE r.level = 'rare') AS rare,
                   COUNT(*) FILTER (WHERE r.level IN ('rare', 'scarce')) AS scarce
            FROM books x LEFT JOIN book_rarity r ON r.book_id = x.id WHERE {cond}""", scoped)[0]
    priced = sum(n for band, n in bands.items() if band is not None)
    return {
        "sections": rows("SELECT LOWER(tag) AS value, COUNT(*) AS books FROM tags WHERE {scope} GROUP BY 1 ORDER BY books DESC, value LIMIT %s",
                         "book_id", limit),
        "subjects": rows("SELECT s.name AS value, COUNT(*) AS books FROM book_subjects bs JOIN subjects s ON s.id = bs.subject_id "
                         "WHERE {scope} GROUP BY s.id, s.name ORDER BY books DESC, s.name LIMIT %s", "bs.book_id", limit),
        "authors": rows("SELECT a.name AS value, COUNT(*) AS books FROM book_authors ba JOIN authors a ON a.id = ba.author_id "
                        "WHERE {scope} GROUP BY a.id, a.name, a.sort_name ORDER BY books DESC, a.sort_name LIMIT %s", "ba.book_id", limit),
        "publishers": rows("SELECT MIN(x.publisher) AS value, COUNT(*) AS books FROM books x WHERE COALESCE(x.publisher, '') <> '' "
                           "AND {scope} GROUP BY LOWER(x.publisher) ORDER BY books DESC, value LIMIT %s", "x.id", limit),
        "decades": rows("SELECT (x.published_year / 10) * 10 AS value, COUNT(*) AS books FROM books x WHERE x.published_year IS NOT NULL "
                        "AND {scope} GROUP BY 1 ORDER BY 1", "x.id"),
        "collections": rows("SELECT c.name AS value, COUNT(cb.book_id) AS books FROM collections c "
                            "LEFT JOIN collection_books cb ON cb.collection_id = c.id AND {scope} GROUP BY c.id, c.name ORDER BY LOWER(c.name)",
                            "cb.book_id"),
        "bindings": rows("SELECT COALESCE(x.binding, 'unknown') AS value, COUNT(*) AS books FROM books x WHERE {scope} "
                         "GROUP BY 1 ORDER BY books DESC, value", "x.id"),
        "values": [{"label": label, "value_from": low, "value_to": high, "books": bands[i]}
                   for i, (low, high, label) in enumerate(VALUE_BANDS) if bands.get(i)],
        "show": {"books": flags["books"], "in_stock": flags["in_stock"], "with_cover": flags["with_cover"],
                 "without_cover": flags["books"] - flags["with_cover"], "priced": priced, "unpriced": flags["books"] - priced,
                 "rare": flags["rare"], "scarce": flags["scarce"]},
    }
