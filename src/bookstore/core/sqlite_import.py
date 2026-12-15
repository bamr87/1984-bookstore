"""The one-way import of a shop's SQLite database (the 0.1 FastAPI app's, schema 8) into this Postgres
schema: the production cutover runs it once (docs/migrating-from-sqlite.md), ``bookstore import_sqlite``.

It opens the file read-only and refuses any schema but 8, and refuses a target that already holds shop
data unless told to replace it. It copies every table keeping its ids, so SKUs, links, saved cursors and the
audit trail keep meaning; turns each old sale into an order with its line, payment and refund; rebuilds the
search vectors; checks every count against the source; writes one ``import.sqlite`` event; and moves each
sequence past the ids it brought in. All of it is one transaction: it lands whole or not at all.

Odd data is expected in a file a shop has written for years, so every value goes through ``Values``,
which converts it for its new column and reports what it had to change. The policy:

- *Fixed and reported* (a warning): a NUL character (Postgres text cannot hold one), bytes that are not
  UTF-8, a date without a zone (read as UTC) or not a date at all, text that is not JSON (kept as a JSON
  string), a number stored as text, a free-text value longer than its new column (cut to fit), a negative
  ticket price (cleared: the copy cannot be sold until it is priced again).
- *Left out and reported* (a warning, and a count that no longer matches, so the command exits 1): a row
  that points at something missing and would have been deleted with it (a link to a missing book or
  author), and a row the shop can rebuild (an embedding, an edition, a market quote, a page of text, a
  cache entry) that cannot be read or that the database refuses.
- *An error, and the whole import rolls back*: what the shop could lose without noticing, a copy of a
  missing book, a sale of a missing copy, a key that does not fit its column, a row of the catalog, the
  stock, the sales or the audit trail that cannot be read or that the database refuses.

An empty string in a column that may be empty becomes NULL (the API has always said a missing value is
null, not ""). Names the old schema kept unique ignoring case (authors, subjects, tags, collections,
locations) are compared again the way Postgres compares them, which folds more than SQLite's ASCII-only
NOCASE did: two that now collide are merged into the lower id and reported.
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
from array import array
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn, Sequence

from django.apps import apps
from django.db import DatabaseError, IntegrityError, connection, models, transaction
from django.db.models.fields import AutoFieldMixin
from django.utils import timezone
from pgvector.django import VectorField

from .. import conf
from ..catalog.models import Author, Book, BookAuthor, BookEdition, BookEmbedding, BookSubject, Collection, CollectionBook, Subject, Tag
from ..catalog.services import reindex, reindex_all
from ..enrich.models import LookupCache
from ..intake.models import Scan, ScanRematch
from ..inventory.models import Copy, Location
from ..library.models import BookChapter, BookPage, BookText, PageEmbedding
from ..market.models import BookRarity, BookValue, MarketIsbn, MarketQuote
from ..sales.models import Channel, Fulfilment, Order, OrderLine, OrderStatus, Payment, PaymentMethod, PaymentStatus, Refund
from ..sales.services import CHANNEL_PAYMENT, PREFIX
from .models import AuditEvent

SCHEMA_VERSION = 8
BATCH = 1000          # rows per INSERT: big enough to be fast, small enough that one refused row costs little to find
SAMPLE = 5            # row keys kept per problem, to show where it is without printing the shop's data
INT32 = (-(2**31), 2**31 - 1)
INT64 = (-(2**63), 2**63 - 1)
MAX_VECTOR_DIMS = 16000   # pgvector's limit for a vector column

# Schema 8's tables. The full-text tables (books_fts, book_pages_fts and their shadow tables) are rebuilt,
# not copied: Postgres keeps its own vectors.
SOURCE_TABLES = (
    "books", "authors", "book_authors", "subjects", "book_subjects", "tags", "collections", "collection_books", "locations",
    "copies", "sales", "events", "scans", "lookup_cache", "book_editions", "book_embeddings", "book_texts", "book_pages",
    "book_chapters", "page_embeddings", "market_quotes", "market_isbns", "book_values", "scan_rematches", "book_rarity",
)
IMPORTED_MODELS = (
    Book, Author, BookAuthor, Subject, BookSubject, Tag, Collection, CollectionBook, Location, Copy, Order, OrderLine, Payment,
    Refund, AuditEvent, Scan, ScanRematch, LookupCache, BookEdition, BookEmbedding, BookText, BookPage, BookChapter, PageEmbedding,
    MarketQuote, MarketIsbn, BookValue, BookRarity,
)


class ImportRefused(Exception):
    """Nothing was imported: the file, its schema or the target is not right for an import. The message says what to do."""


class ImportAborted(Exception):
    """The import found errors and rolled everything back; ``report`` lists them."""

    def __init__(self, report: "Report"):
        super().__init__(f"{len(report.errors)} error(s); nothing was imported")
        self.report = report


# -- what the import found ---------------------------------------------------------------------------
@dataclass
class Problem:
    level: str                 # "error" rolls the import back; "warning" was fixed or left out, and is reported
    table: str
    column: str | None
    message: str
    count: int = 0
    keys: list[str] = field(default_factory=list)   # the first few rows it happened in (ids, never values)

    def as_dict(self) -> dict[str, Any]:
        return {"level": self.level, "table": self.table, "column": self.column, "message": self.message, "count": self.count,
                "keys": self.keys}

    def __str__(self) -> str:
        where = f"{self.table}.{self.column}" if self.column else self.table
        times = "once" if self.count == 1 else f"{self.count:,} times"
        rows = f", at {', '.join(self.keys)}{', ...' if self.count > len(self.keys) else ''}" if self.keys else ""
        return f"{self.level:7}  {where}: {self.message} ({times}{rows})"


class Problems:
    """Problems gathered by kind, so ten thousand bad dates are one line with a count and a few row keys."""

    def __init__(self) -> None:
        self._by: dict[tuple[str, str, str | None, str], Problem] = {}

    def add(self, level: str, table: str, column: str | None, message: str, key: Any = None) -> None:
        problem = self._by.get((level, table, column, message))
        if problem is None:
            problem = self._by[(level, table, column, message)] = Problem(level, table, column, message)
        problem.count += 1
        if key is not None and len(problem.keys) < SAMPLE:
            problem.keys.append(str(key))

    def all(self) -> list[Problem]:
        return sorted(self._by.values(), key=lambda p: (p.level != "error", p.table, p.column or "", p.message))


@dataclass
class Check:
    """One count the import is verified by: rows the source says should arrive, and rows that did."""

    table: str
    source: str
    expected: int
    imported: int

    @property
    def ok(self) -> bool:
        return self.expected == self.imported

    def as_dict(self) -> dict[str, Any]:
        return {"table": self.table, "source": self.source, "expected": self.expected, "imported": self.imported, "ok": self.ok}


@dataclass
class Report:
    path: str
    schema: int
    dry_run: bool
    emptied: list[str] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    sequences: int = 0
    seconds: float = 0.0
    committed: bool = False

    @property
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if p.level == "error"]

    @property
    def warnings(self) -> list[Problem]:
        return [p for p in self.problems if p.level == "warning"]

    @property
    def mismatches(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    @property
    def ok(self) -> bool:
        return not self.errors and not self.mismatches

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "schema": self.schema, "dry_run": self.dry_run, "committed": self.committed, "ok": self.ok,
                "emptied": self.emptied, "checks": [c.as_dict() for c in self.checks],
                "problems": [p.as_dict() for p in self.problems], "sequences_reset": self.sequences, "seconds": round(self.seconds, 2)}

    def text(self) -> str:
        if self.committed:
            outcome = "imported"
        elif self.dry_run and not self.errors:
            outcome = "dry run: everything was read and checked, then rolled back"
        else:
            outcome = "rolled back: nothing was imported"
        lines = [f"Import of {self.path} (schema {self.schema}): {outcome}"]
        if self.emptied:
            lines.append(f"Emptied first (--replace): {', '.join(self.emptied)}")
        if self.checks:
            width = max(len(c.table) for c in self.checks)
            swidth = max(len(c.source) for c in self.checks)
            lines += ["", f"{'table':{width}}  {'from':{swidth}}  {'expected':>9}  {'imported':>9}",
                      *(f"{c.table:{width}}  {c.source:{swidth}}  {c.expected:>9,}  {c.imported:>9,}  {'ok' if c.ok else 'MISMATCH'}"
                        for c in self.checks)]
        if self.problems:
            lines += ["", f"Problems ({len(self.errors)} error(s), {len(self.warnings)} warning(s)):", *(f"  {p}" for p in self.problems)]
        else:
            lines += ["", "No problems found."]
        if self.committed:
            lines.append(f"Id sequences moved past the imported ids: {self.sequences}")
        lines.append(f"Took {self.seconds:.1f} s")
        return "\n".join(lines)


# -- converting values -------------------------------------------------------------------------------
class _Missing(Exception):
    """A row cannot be built (a required value is missing or unusable). Already reported: as an error in a table the
    shop cannot lose a row of, which rolls the import back; elsewhere as a warning, and the row is left out."""


class Values:
    """Turns what SQLite hands back (any type in any column: SQLite does not enforce them) into what a Django
    field stores, fixing what can be fixed without changing its meaning and reporting every fix."""

    def __init__(self, problems: Problems, started: datetime):
        self.problems = problems
        self.started = started

    def converter(self, model: type[models.Model], f: models.Field, table: str, essential: bool = True) -> Callable[[Any, Any], Any]:
        """A function ``(value, row key) -> value`` for one field, chosen by its type. ``essential``: whether a row
        that cannot be built is an error (the catalog, stock and sales) or is left out (what the shop can rebuild)."""
        if isinstance(f, models.ForeignKey):
            return self._integer(f, table, essential, INT64 if isinstance(f.target_field, models.BigIntegerField) else INT32)
        if isinstance(f, models.BooleanField):
            return self._boolean(f, table, essential)
        if isinstance(f, models.FloatField):
            return self._real(f, table, essential)
        if isinstance(f, models.DateTimeField):
            return self._when(f, table, essential)
        if isinstance(f, models.JSONField):
            return self._json(f, table, essential)
        if isinstance(f, models.BigIntegerField):
            return self._integer(f, table, essential, INT64)
        if isinstance(f, models.IntegerField):
            return self._integer(f, table, essential, INT32)
        if isinstance(f, (models.CharField, models.TextField)):
            return self._text(model, f, table, essential)
        raise TypeError(f"the importer does not know how to fill {model.__name__}.{f.name} ({type(f).__name__})")

    def _fail(self, table: str, column: str, what: str, key: Any, essential: bool) -> NoReturn:
        if essential:
            self.problems.add("error", table, column, what, key)
        else:
            self.problems.add("warning", table, column, f"{what}; row left out", key)
        raise _Missing(column)

    def _missing(self, f: models.Field, table: str, key: Any, essential: bool) -> Any:
        if f.null:
            return None
        if f.has_default():
            self.problems.add("warning", table, f.column, "missing where a value is required; set to the column's default", key)
            return f.get_default()
        self._fail(table, f.column, "missing where a value is required", key, essential)

    def _unreadable(self, f: models.Field, table: str, key: Any, what: str, essential: bool) -> Any:
        if f.null:
            self.problems.add("warning", table, f.column, f"{what}; left empty", key)
            return None
        self._fail(table, f.column, what, key, essential)

    def _text(self, model: type[models.Model], f: models.Field, table: str, essential: bool) -> Callable[[Any, Any], Any]:
        max_length = f.max_length if isinstance(f, models.CharField) else None
        keyed = f.primary_key or f.unique or any(
            isinstance(c, models.UniqueConstraint) and f.name in (c.fields or ()) for c in model._meta.constraints)
        choices = {str(value) for value, _label in f.flatchoices} if f.choices else None
        column = f.column

        def convert(value: Any, key: Any) -> Any:
            if value is None or (value == "" and f.null):
                return self._missing(f, table, key, essential) if value is None else None
            if isinstance(value, bytes):
                self.problems.add("warning", table, column, "bytes in a text column; read as UTF-8", key)
                value = value.decode("utf-8", "replace")
            elif not isinstance(value, str):
                value = str(value)   # SQLite stores 1984 as a number in a column without text affinity; its text is the value
            if "\x00" in value:
                self.problems.add("warning", table, column, "NUL characters removed (Postgres text cannot hold them)", key)
                value = value.replace("\x00", "")
            if choices is not None and value not in choices:
                if f.null:
                    self.problems.add("warning", table, column, "not one of the allowed values; left empty", key)
                    return None
                self._fail(table, column, "not one of the allowed values", key, essential)
            if max_length and len(value) > max_length:
                if column.startswith("isbn") and f.null:
                    self.problems.add("warning", table, column, f"longer than an ISBN ({max_length}); left empty", key)
                    return None
                if keyed or choices is not None:
                    self._fail(table, column, f"longer than its column allows ({max_length}) and part of a key", key, essential)
                self.problems.add("warning", table, column, f"longer than its column allows ({max_length}); cut to fit", key)
                value = value[:max_length]
            return value

        return convert

    def _integer(self, f: models.Field, table: str, essential: bool, bounds: tuple[int, int]) -> Callable[[Any, Any], Any]:
        column = f.column

        def convert(value: Any, key: Any) -> Any:
            if value is None or value == "":
                return self._missing(f, table, key, essential)
            if isinstance(value, bool):
                value = int(value)
            elif isinstance(value, float):
                if not math.isfinite(value):
                    return self._unreadable(f, table, key, "not a number", essential)
                if not value.is_integer():
                    self.problems.add("warning", table, column, "a fraction in a whole-number column; rounded", key)
                value = round(value)
            elif isinstance(value, str):
                try:
                    value = int(value.strip())
                except ValueError:
                    return self._unreadable(f, table, key, "text that is not a whole number", essential)
                self.problems.add("warning", table, column, "a number stored as text; read as the number", key)
            elif not isinstance(value, int):
                return self._unreadable(f, table, key, "not a number", essential)
            if not bounds[0] <= value <= bounds[1]:
                return self._unreadable(f, table, key, "a number too large for its column", essential)
            return value

        return convert

    def _real(self, f: models.Field, table: str, essential: bool) -> Callable[[Any, Any], Any]:
        def convert(value: Any, key: Any) -> Any:
            if value is None or value == "":
                return self._missing(f, table, key, essential)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            if isinstance(value, str):
                try:
                    number = float(value.strip())
                except ValueError:
                    return self._unreadable(f, table, key, "text that is not a number", essential)
                self.problems.add("warning", table, f.column, "a number stored as text; read as the number", key)
                return number
            return self._unreadable(f, table, key, "not a number", essential)

        return convert

    def _boolean(self, f: models.Field, table: str, essential: bool) -> Callable[[Any, Any], Any]:
        def convert(value: Any, key: Any) -> Any:
            if value is None or value == "":
                return self._missing(f, table, key, essential)
            if isinstance(value, (int, float)) and value in (0, 1):
                return bool(value)
            text = str(value).strip().lower()
            if text in ("1", "true", "yes", "t", "y", "0", "false", "no", "f", "n"):
                self.problems.add("warning", table, f.column, "a true/false stored as text; read as such", key)
                return text in ("1", "true", "yes", "t", "y")
            self.problems.add("warning", table, f.column, "not 0 or 1; read as true when not zero or empty", key)
            return bool(value)

        return convert

    def _when(self, f: models.Field, table: str, essential: bool) -> Callable[[Any, Any], Any]:
        def convert(value: Any, key: Any) -> Any:
            if value is None or value == "":
                return self._missing(f, table, key, essential)
            moment = None
            if isinstance(value, str):
                try:
                    moment = datetime.fromisoformat(value.strip())
                except ValueError:
                    moment = None
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                try:
                    moment = datetime.fromtimestamp(value, UTC)
                    self.problems.add("warning", table, f.column, "a number read as a Unix time", key)
                except (OverflowError, OSError, ValueError):
                    moment = None
            if moment is None:
                if f.null:
                    self.problems.add("warning", table, f.column, "not a date and time; left empty", key)
                    return None
                self.problems.add("warning", table, f.column, "not a date and time; set to the time of the import", key)
                return self.started
            return moment if moment.tzinfo else moment.replace(tzinfo=UTC)   # the old app wrote UTC throughout

        return convert

    def _json(self, f: models.Field, table: str, essential: bool) -> Callable[[Any, Any], Any]:
        column = f.column

        def convert(value: Any, key: Any) -> Any:
            if value is None or value == "":
                if value == "" and not f.null and not f.has_default():
                    self.problems.add("warning", table, column, "empty where JSON was expected; kept as an empty JSON string", key)
                    return ""
                return None if f.null else (f.get_default() if value == "" else self._missing(f, table, key, essential))
            if isinstance(value, bytes):
                self.problems.add("warning", table, column, "bytes where JSON was expected; read as UTF-8", key)
                value = value.decode("utf-8", "replace")
            if not isinstance(value, str):
                return value   # a bare number is JSON already
            odd: list[str] = []
            try:
                data = json.loads(value, parse_constant=lambda name: odd.append(name))
            except ValueError:
                self.problems.add("warning", table, column, "not JSON; kept as a JSON string", key)
                data = value
            if odd:
                self.problems.add("warning", table, column, "NaN or Infinity in JSON (Postgres refuses them); set to null", key)
            if "\\u" in value or "\x00" in value:
                cleaned = _clean_json(data)
                if cleaned != data:
                    self.problems.add("warning", table, column, "NUL characters or broken surrogates in JSON removed", key)
                    data = cleaned
            return data

        return convert


def _clean_json(data: Any) -> Any:
    """``data`` without what jsonb refuses: NUL characters and lone surrogates (from ``\\u0000``, ``\\ud800``)."""
    if isinstance(data, str):
        text = data.replace("\x00", "")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = text.encode("utf-8", "replace").decode("utf-8")
        return text
    if isinstance(data, list):
        return [_clean_json(item) for item in data]
    if isinstance(data, dict):
        return {_clean_json(k): _clean_json(v) for k, v in data.items()}
    return data


def embedding_values(blob: Any, dims: Any) -> tuple[list[float] | None, str | None]:
    """An embedding as the old app stored it (``dims`` float32s, the machine's byte order: little-endian on every
    machine it ran on) as a list for pgvector; or None and why it cannot be one."""
    if not isinstance(blob, bytes):
        return None, "the vector is not a blob"
    if not isinstance(dims, int) or not 1 <= dims <= MAX_VECTOR_DIMS:
        return None, f"dims is not between 1 and {MAX_VECTOR_DIMS}"
    if len(blob) != dims * 4:
        return None, "the vector's size does not match its dims"
    values = array("f")
    values.frombytes(blob)
    if sys.byteorder == "big":
        values.byteswap()
    floats = values.tolist()
    if not all(map(math.isfinite, floats)):
        return None, "the vector holds NaN or infinity"
    return floats, None


# -- reading the file --------------------------------------------------------------------------------
def open_source(path: str | Path) -> tuple[sqlite3.Connection, int]:
    """The file opened read-only, after checking it is a sound schema-8 database. Raises ``ImportRefused``."""
    file = Path(path).expanduser()
    if not file.is_file():
        raise ImportRefused(f"no SQLite database at {file}")
    conn = sqlite3.connect(f"{file.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if version == SCHEMA_VERSION:
            health = [row[0] for row in conn.execute("PRAGMA quick_check")]
        else:
            health = ["ok"]
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise ImportRefused(f"{file} is not a readable SQLite database ({exc})") from exc
    if version == 0 or "books" not in tables:
        conn.close()
        raise ImportRefused(f"{file} is not a 1984 Bookstore database (it has no schema version or no books table)")
    if version < SCHEMA_VERSION:
        conn.close()
        raise ImportRefused(
            f"{file} is at schema {version}; this importer reads schema {SCHEMA_VERSION}. Upgrade the file first with the "
            f"0.1 release of 1984 Bookstore (the FastAPI app), which migrates a database when it opens it: back the file up, "
            f"then run `bookstore --db {file} init` with that release, and import again.")
    if version > SCHEMA_VERSION:
        conn.close()
        raise ImportRefused(f"{file} is at schema {version}, newer than this importer knows ({SCHEMA_VERSION}); use a release that reads it")
    missing = [t for t in SOURCE_TABLES if t not in tables]
    if missing:
        conn.close()
        raise ImportRefused(f"{file} says schema {SCHEMA_VERSION} but has no table {', '.join(missing)}: it is damaged or not the shop's")
    if health != ["ok"]:
        conn.close()
        raise ImportRefused(f"{file} is damaged (SQLite's quick_check: {'; '.join(health[:3])}); restore it from a backup")
    return conn, version


# -- the target --------------------------------------------------------------------------------------
def shop_models() -> list[type[models.Model]]:
    """The models the import writes, and every model that points at one of them (a shipment at its order, and
    whatever the other areas add): what ``--replace`` empties, and what must be empty without it."""
    found: list[type[models.Model]] = list(IMPORTED_MODELS)
    changed = True
    while changed:
        changed = False
        for model in apps.get_models(include_auto_created=True):
            if model in found or model._meta.proxy or not model._meta.managed:
                continue
            if any(f.is_relation and f.concrete and f.related_model in found for f in model._meta.get_fields()):
                found.append(model)
                changed = True
    return found


def _occupied(targets: list[type[models.Model]]) -> list[str]:
    return [f"{m._meta.db_table} ({m.objects.count():,})" for m in targets if m.objects.exists()]


def _empty(targets: list[type[models.Model]]) -> list[str]:
    """TRUNCATE every table in one statement (Postgres rolls it back with the transaction)."""
    tables = [m._meta.db_table for m in targets]
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")   # settles pending checks first: TRUNCATE refuses a table that has some
        cur.execute("TRUNCATE " + ", ".join(connection.ops.quote_name(t) for t in tables))
        cur.execute("SET CONSTRAINTS ALL DEFERRED")
    return tables


def _fold(names: list[str]) -> list[str]:
    """Each name lowered by Postgres itself, the way the case-insensitive unique indexes compare them."""
    if not names:
        return []
    with connection.cursor() as cur:
        cur.execute("SELECT lower(n) FROM unnest(%s::text[]) WITH ORDINALITY AS t(n, i) ORDER BY i", [names])
        return [row[0] for row in cur.fetchall()]


# -- the import --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Ref:
    attname: str           # the model's name for the reference (page_embeddings' page_row_id is ``page_id``)
    parent: str            # the source table it points into
    missing: str           # "skip": leave the row out (it would have been deleted with its parent); "null": clear it; "error"


class Importer:
    def __init__(self, src: sqlite3.Connection, problems: Problems, progress: Callable[[str, int, float], None] | None = None):
        self.src = src
        self.problems = problems
        self.progress = progress
        self.started = timezone.now()
        self.values = Values(problems, self.started)
        self.ids: dict[str, set[Any]] = defaultdict(set)     # what arrived, by source table: references are checked against it
        self.remap: dict[str, dict[int, int]] = defaultdict(dict)   # merged names: old id -> the id kept
        self.titles: dict[int, str] = {}
        self.skus: dict[int, str] = {}
        self._table: str | None = None
        src.text_factory = self._decode

    def _decode(self, raw: bytes) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            if self._table is not None:   # None while reading a table a second time (its tag names), so a value counts once
                self.problems.add("warning", self._table, None, "text that was not valid UTF-8; the bad bytes became U+FFFD")
            return raw.decode("utf-8", "replace")

    def run(self) -> None:
        self.books()
        self.names("authors", Author, "name")
        self.names("subjects", Subject, "name")
        self.copy("book_authors", BookAuthor, key=lambda r: f"{r['book_id']}/{r['author_id']}",
                  refs=[_Ref("book_id", "books", "skip"), _Ref("author_id", "authors", "skip")], unique=("book_id", "author_id"))
        self.copy("book_subjects", BookSubject, key=lambda r: f"{r['book_id']}/{r['subject_id']}",
                  refs=[_Ref("book_id", "books", "skip"), _Ref("subject_id", "subjects", "skip")], unique=("book_id", "subject_id"))
        self.tags()
        self.names("collections", Collection, "name")
        self.copy("collection_books", CollectionBook, key=lambda r: f"{r['collection_id']}/{r['book_id']}",
                  refs=[_Ref("collection_id", "collections", "skip"), _Ref("book_id", "books", "skip")],
                  unique=("collection_id", "book_id"))
        self.names("locations", Location, "path", refs=[_Ref("parent_id", "locations", "null")])
        self.copies()
        self.sales()
        self.events()
        self.copy("scans", Scan, refs=[_Ref("book_id", "books", "null")])
        self.copy("scan_rematches", ScanRematch, refs=[_Ref("scan_id", "scans", "skip")], essential=False)
        self.copy("lookup_cache", LookupCache, key=lambda r: "(a cache key)", essential=False)
        self.copy("book_editions", BookEdition, key=lambda r: f"{r['book_id']}/{r['edition_key']}",
                  refs=[_Ref("book_id", "books", "skip")], essential=False)
        self.copy("book_embeddings", BookEmbedding, key=lambda r: r["book_id"], refs=[_Ref("book_id", "books", "skip")],
                  essential=False, embedding=True)
        self.copy("book_texts", BookText, refs=[_Ref("book_id", "books", "skip")])
        self.copy("book_pages", BookPage, refs=[_Ref("text_id", "book_texts", "skip")], essential=False)
        self.copy("book_chapters", BookChapter, key=lambda r: f"{r['text_id']}/{r['ordinal']}",
                  refs=[_Ref("text_id", "book_texts", "skip")], essential=False)
        self.copy("page_embeddings", PageEmbedding, key=lambda r: r["page_row_id"], refs=[_Ref("page_id", "book_pages", "skip")],
                  essential=False, embedding=True)
        self.copy("market_quotes", MarketQuote, refs=[_Ref("book_id", "books", "null")], essential=False, prepare=self._quote)
        self.copy("market_isbns", MarketIsbn, key=lambda r: f"{r['book_id']}/{r['isbn13']}", refs=[_Ref("book_id", "books", "skip")],
                  essential=False)
        self.copy("book_values", BookValue, key=lambda r: r["book_id"], refs=[_Ref("book_id", "books", "skip")], essential=False)
        self.copy("book_rarity", BookRarity, key=lambda r: r["book_id"], refs=[_Ref("book_id", "books", "skip")], essential=False)

    # -- the generic copy ----------------------------------------------------------------------------
    def _plan(self, model: type[models.Model], table: str, essential: bool = True) -> list[tuple[str, str, Callable]]:
        source = {row[1] for row in self.src.execute(f'PRAGMA table_info("{table}")')}   # table names are this module's constants
        plan = []
        for f in model._meta.concrete_fields:
            if isinstance(f, (models.GeneratedField, VectorField)) or f.column not in source:
                continue
            plan.append((f.attname, f.column, self.values.converter(model, f, table, essential)))
        return plan

    def _rows(self, table: str, order: str = "rowid") -> Iterator[sqlite3.Row]:
        self._table = table
        cursor = self.src.execute(f'SELECT * FROM "{table}" ORDER BY {order}')   # constants, never input
        while batch := cursor.fetchmany(BATCH):
            yield from batch

    def convert(self, model: type[models.Model], table: str, row: sqlite3.Row, plan: list, key: Any) -> dict[str, Any] | None:
        """One row's values for ``model``, or None when a required value could not be made (already reported)."""
        try:
            return {attname: fn(row[column], key) for attname, column, fn in plan}
        except _Missing:
            return None

    def check_refs(self, table: str, data: dict[str, Any], refs: Sequence[_Ref], key: Any) -> bool:
        """Point each reference at the row it means (a merged name's kept id); False when the row must be left out."""
        for ref in refs:
            target = data.get(ref.attname)
            if target is None:
                continue
            target = self.remap[ref.parent].get(target, target)
            data[ref.attname] = target
            if target in self.ids[ref.parent]:
                continue
            if ref.missing == "null":
                self.problems.add("warning", table, ref.attname, f"points at a missing {ref.parent} row; cleared", key)
                data[ref.attname] = None
            elif ref.missing == "skip":
                self.problems.add("warning", table, ref.attname, f"points at a missing {ref.parent} row; row left out", key)
                return False
            else:
                self.problems.add("error", table, ref.attname, f"points at a missing {ref.parent} row", key)
                return False
        return True

    def copy(self, table: str, model: type[models.Model], *, key: Callable[[sqlite3.Row], Any] | None = None,
             refs: Sequence[_Ref] = (), unique: tuple[str, ...] = (), essential: bool = True, embedding: bool = False,
             prepare: Callable[[dict[str, Any], Any], bool] | None = None) -> None:
        """Copy one table in batches. ``essential`` says whether a row that cannot be read, or that the database
        refuses, is an error (the catalog, stock, sales and the trail) or a warning and left out (what the shop can
        rebuild: embeddings, editions, quotes, page text, the cache)."""
        clock = time.monotonic()
        plan = self._plan(model, table, essential)
        pk = model._meta.pk.attname
        if key is None:
            key = (lambda r: r["id"]) if any(column == "id" for _a, column, _f in plan) else (lambda r: None)
        seen: set[tuple] = set()
        batch: list[models.Model] = []
        saved = 0
        for row in self._rows(table):
            row_key = key(row)
            data = self.convert(model, table, row, plan, row_key)
            if data is None:
                continue
            if refs and not self.check_refs(table, data, refs, row_key):
                continue
            if unique:
                pair = tuple(data[c] for c in unique)
                if pair in seen:   # two links became one when their names were merged
                    self.problems.add("warning", table, None, "the same link twice after merging names; one kept", row_key)
                    continue
                seen.add(pair)
            if embedding:
                floats, why = embedding_values(row["vector"], data.get("dims"))
                if floats is None:
                    self.problems.add("warning", table, "vector", f"{why}; left out (embed it again)", row_key)
                    continue
                data["vector"] = floats
            if prepare and not prepare(data, row_key):
                continue
            batch.append(model(**data))
            if len(batch) >= BATCH:
                saved += self.save(model, table, batch, essential, pk)
                batch = []
        saved += self.save(model, table, batch, essential, pk)
        if self.progress:
            self.progress(table, saved, time.monotonic() - clock)

    def save(self, model: type[models.Model], table: str, objs: list[models.Model], essential: bool, pk: str) -> int:
        """Insert a batch; when the database refuses it, insert its rows one by one to find (and report) the ones it refuses."""
        if not objs:
            return 0
        try:
            with transaction.atomic():
                model.objects.bulk_create(objs)
            self.ids[table].update(getattr(o, pk) for o in objs)
            return len(objs)
        except DatabaseError:
            pass   # one row in the batch is refused: find it below, row by row, and report it there
        saved = 0
        for obj in objs:
            try:
                with transaction.atomic():
                    model.objects.bulk_create([obj])
            except DatabaseError as exc:
                why = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                if essential:
                    self.problems.add("error", table, None, f"refused by the database: {why}", getattr(obj, pk))
                else:
                    self.problems.add("warning", table, None, f"refused by the database: {why}; row left out", getattr(obj, pk))
                continue
            self.ids[table].add(getattr(obj, pk))
            saved += 1
        return saved

    # -- tables that need more than a copy -----------------------------------------------------------
    def books(self) -> None:
        def remember(data: dict[str, Any], _key: Any) -> bool:
            self.titles[data["id"]] = data["title"]
            return True

        self.copy("books", Book, prepare=remember)

    def names(self, table: str, model: type[models.Model], column: str, refs: Sequence[_Ref] = ()) -> None:
        """A table whose names are unique ignoring case: rows whose names Postgres folds to the same text are
        merged into the lowest id (SQLite's NOCASE folded only A-Z, so "Émile" and "émile" were two)."""
        clock = time.monotonic()
        plan = self._plan(model, table)
        rows: list[dict[str, Any]] = []
        for row in self._rows(table, "id"):
            data = self.convert(model, table, row, plan, row["id"])
            if data is not None:
                rows.append(data)
        kept: dict[str, int] = {}
        survivors = []
        for data, folded in zip(rows, _fold([d[column] for d in rows]), strict=True):
            if folded in kept:
                self.remap[table][data["id"]] = kept[folded]
                self.problems.add("warning", table, column, "the same name as another row once case is ignored; merged into it",
                                  f"{data['id']}->{kept[folded]}")
                continue
            kept[folded] = data["id"]
            survivors.append(data)
        self.ids[table].update(d["id"] for d in survivors)   # a location's parent can come later in the table
        objs = []
        for data in survivors:
            if refs and not self.check_refs(table, data, refs, data["id"]):
                continue
            objs.append(model(**data))
        saved = 0
        for start in range(0, len(objs), BATCH):
            saved += self.save(model, table, objs[start:start + BATCH], True, "id")
        if self.progress:
            self.progress(table, saved, time.monotonic() - clock)

    def tags(self) -> None:
        """Tags are unique per book ignoring case; two that Postgres folds together on one book become one."""
        self._table = None
        tags = sorted({str(row[0]).replace("\x00", "") for row in self.src.execute("SELECT DISTINCT tag FROM tags")})
        folded = dict(zip(tags, _fold(tags), strict=True))   # cleaned as the copy cleans them: Postgres refuses NUL
        seen: set[tuple[int, str]] = set()

        def once(data: dict[str, Any], key: Any) -> bool:
            pair = (data["book_id"], folded.get(data["tag"], data["tag"].lower()))
            if pair in seen:
                self.problems.add("warning", "tags", "tag", "the same tag twice on one book once case is ignored; one kept", key)
                return False
            seen.add(pair)
            return True

        self.copy("tags", Tag, key=lambda r: f"{r['book_id']}/(tag)", refs=[_Ref("book_id", "books", "skip")], prepare=once)

    def copies(self) -> None:
        def fix(data: dict[str, Any], key: Any) -> bool:
            for column in ("price_cents", "cost_cents"):
                if data.get(column) is not None and data[column] < 0:
                    self.problems.add("warning", "copies", column, "negative; cleared (price the copy again before selling it)", key)
                    data[column] = None
            data["updated_at"] = data.get("sold_at") or data.get("acquired_at") or self.started
            self.skus[data["id"]] = data["sku"]
            return True

        self.copy("copies", Copy, refs=[_Ref("book_id", "books", "error"), _Ref("location_id", "locations", "null")], prepare=fix)

    def sales(self) -> None:
        """Each old sale becomes a fulfilled order of one line, with its payment (when it cost anything) and, when the
        copy came back, its refund. Order and line keep the sale's id, so the trail's ``sale_id`` still finds them."""
        clock = time.monotonic()
        # The old sales table has no model here; these fields describe its columns, so its values are read like any other.
        fields = {"id": models.BigIntegerField(), "copy_id": models.BigIntegerField(), "book_id": models.BigIntegerField(),
                  "price_cents": models.IntegerField(), "cost_cents": models.IntegerField(null=True),
                  "channel": models.TextField(default="store"), "sold_at": models.DateTimeField(),
                  "returned_at": models.DateTimeField(null=True)}
        for name, f in fields.items():
            f.set_attributes_from_name(name)
        convert = {name: self.values.converter(OrderLine, f, "sales") for name, f in fields.items()}
        sales = []
        for row in self._rows("sales", "id"):
            try:
                sale = {name: fn(row[name], row["id"]) for name, fn in convert.items()}
            except _Missing:
                continue
            ok = True
            if sale["copy_id"] not in self.ids["copies"]:
                self.problems.add("error", "sales", "copy_id", "a sale of a copy that is not in the file", sale["id"])
                ok = False
            if sale["book_id"] not in self.ids["books"]:
                self.problems.add("error", "sales", "book_id", "a sale of a book that is not in the file", sale["id"])
                ok = False
            if sale["price_cents"] < 0:
                self.problems.add("error", "sales", "price_cents", "a negative price, which an order line cannot hold", sale["id"])
                ok = False
            if ok:
                sales.append(sale)

        unreturned: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for sale in sales:
            if sale["returned_at"] is None:
                unreturned[sale["copy_id"]].append(sale)
        superseded: dict[int, int] = {}   # an older unreturned sale of a copy sold again -> the sale kept active
        for copy_id, open_sales in unreturned.items():
            if len(open_sales) > 1:
                latest = max(open_sales, key=lambda s: (s["sold_at"], s["id"]))
                for sale in open_sales:
                    if sale is not latest:
                        superseded[sale["id"]] = latest["id"]
                        self.problems.add("warning", "sales", "copy_id",
                                          "a copy sold again without this sale being returned; the latest sale stays active, "
                                          "this one is kept inactive and its order marked for attention",
                                          f"{sale['id']} (copy {copy_id})")

        currency = conf.current().currency
        orders, lines, payments, refunds = [], [], [], []
        for sale in sales:
            sid, price, at, back = sale["id"], sale["price_cents"], sale["sold_at"], sale["returned_at"]
            named = str(sale["channel"] or "").strip()
            channel = named.lower() if named.lower() in Channel.values else Channel.OTHER
            data = {"imported_from": "sqlite", "sale_id": sid}
            if named != channel:
                data["channel"] = named
            refunded = back is not None and price > 0
            note = ""
            if sid in superseded:
                note = (f"Imported: copy {self.skus[sale['copy_id']]} was sold again on sale {superseded[sid]} without this sale "
                        "being returned; this line is no longer active.")
            orders.append(Order(
                id=sid, number=f"{PREFIX[channel]}-{sid:06d}", channel=channel, status=OrderStatus.FULFILLED,
                payment_status=PaymentStatus.REFUNDED if refunded else PaymentStatus.PAID, fulfilment=Fulfilment.CARRY_OUT,
                currency=currency, subtotal_cents=price, total_cents=price, channel_data=data, needs_attention=bool(note),
                attention_reason=note, created_at=at, updated_at=back or at, placed_at=at, paid_at=at, fulfilled_at=at))
            lines.append(OrderLine(
                id=sid, order_id=sid, copy_id=sale["copy_id"], book_id=sale["book_id"], sku=self.skus[sale["copy_id"]],
                title=self.titles.get(sale["book_id"], ""), price_cents=price, cost_cents=sale["cost_cents"],
                active=back is None and sid not in superseded, returned_at=back, refund_cents=price if refunded else 0))
            method = CHANNEL_PAYMENT.get(channel, PaymentMethod.OTHER)
            if price > 0:
                payments.append(Payment(id=sid, order_id=sid, method=method, amount_cents=price, reference=f"legacy-sale-{sid}",
                                        received_at=at))
            if refunded:
                refunds.append(Refund(id=sid, order_id=sid, amount_cents=price, method=method, reference=f"legacy-sale-{sid}",
                                      reason="returned", line_ids=[sid], created_at=back))
        for model, table, objs in ((Order, "orders", orders), (OrderLine, "order_lines", lines), (Payment, "payments", payments),
                                   (Refund, "refunds", refunds)):
            for start in range(0, len(objs), BATCH):
                self.save(model, table, objs[start:start + BATCH], True, "id")
        if self.progress:
            self.progress("sales -> orders", len(self.ids["orders"]), time.monotonic() - clock)

    def events(self) -> None:
        """The old trail, as it was (no actor: nobody signed in then). A sale's events also name its order, which kept the sale's id."""
        def link(data: dict[str, Any], _key: Any) -> bool:
            detail = data.get("detail")
            sale_id = detail.get("sale_id") if isinstance(detail, dict) else None
            if isinstance(sale_id, int) and sale_id in self.ids["orders"]:
                data["order_id"] = sale_id
            return True

        self.copy("events", AuditEvent, prepare=link)

    def _quote(self, data: dict[str, Any], key: Any) -> bool:
        if data.get("isbn13") is None and data.get("book_id") is None:
            self.problems.add("warning", "market_quotes", None, "neither an ISBN nor a book to price; row left out", key)
            return False
        return True

    # -- after the rows ------------------------------------------------------------------------------
    def search_vectors(self) -> None:
        """Every book's search vector at once; when one book's text is too big for a vector (Postgres caps one at
        1 MB), book by book, reporting the ones left unindexed."""
        clock = time.monotonic()
        try:
            with transaction.atomic():
                reindex_all()
        except DatabaseError:
            for book_id in Book.objects.order_by("id").values_list("id", flat=True):
                try:
                    with transaction.atomic():
                        reindex(book_id)
                except DatabaseError as exc:
                    self.problems.add("warning", "books", "search_vector",
                                      f"no search vector ({str(exc).splitlines()[0]}); search will not find it until it is shortened",
                                      book_id)
        if self.progress:
            self.progress("search vectors", Book.objects.filter(search_vector__isnull=False).count(), time.monotonic() - clock)

    def verify(self) -> list[Check]:
        def source(sql: str) -> int:
            return self.src.execute(sql).fetchone()[0]

        checks = []
        for table in SOURCE_TABLES:
            if table == "sales":
                continue
            model = next(m for m in IMPORTED_MODELS if m._meta.db_table == table)
            checks.append(Check(table, table, source(f'SELECT count(*) FROM "{table}"'), model.objects.count()))
        sales = source("SELECT count(*) FROM sales")
        priced = source("SELECT count(*) FROM sales WHERE price_cents > 0")
        returned = source("SELECT count(*) FROM sales WHERE price_cents > 0 AND NULLIF(returned_at, '') IS NOT NULL")
        checks += [Check("orders", "sales", sales, Order.objects.count()), Check("order_lines", "sales", sales, OrderLine.objects.count()),
                   Check("payments", "sales with a price", priced, Payment.objects.count()),
                   Check("refunds", "returned sales with a price", returned, Refund.objects.count()),
                   Check("books (search vector)", "books", source("SELECT count(*) FROM books"),
                         Book.objects.filter(search_vector__isnull=False).count())]
        return checks

    def settle_constraints(self) -> None:
        """Check now the foreign keys Postgres would check at commit, so a dry run finds what a real run would."""
        try:
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        except IntegrityError as exc:
            self.problems.add("error", "(constraints)", None, f"the imported rows break a constraint: {str(exc).splitlines()[0]}")
            return
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL DEFERRED")

    def reset_sequences(self, targets: list[type[models.Model]]) -> int:
        """Move each id sequence that is behind its table to the largest id in it; return how many moved. Only
        forwards: sequences are not transactional, so a run that rolls back after this must not leave one pointing
        at ids in use. An empty table's sequence is left alone, so the shop's first order is still number 1."""
        moved = 0
        with connection.cursor() as cur:
            for model in targets:
                pk = model._meta.pk
                if not isinstance(pk, AutoFieldMixin):
                    continue
                table, column = model._meta.db_table, pk.column
                cur.execute("SELECT pg_get_serial_sequence(%s, %s)", [table, column])
                sequence = cur.fetchone()[0]
                if sequence is None:
                    continue
                # identifiers from the model's own metadata, quoted; values as parameters
                cur.execute(f"SELECT MAX({connection.ops.quote_name(column)}) FROM {connection.ops.quote_name(table)}")
                top = cur.fetchone()[0]
                cur.execute("SELECT pg_sequence_last_value(%s::regclass)", [sequence])
                last = cur.fetchone()[0]
                if top is not None and top > (last or 0):
                    cur.execute("SELECT setval(%s::regclass, %s)", [sequence, top])
                    moved += 1
        return moved


def import_sqlite(path: str | Path, *, dry_run: bool = False, replace: bool = False,
                  progress: Callable[[str, int, float], None] | None = None) -> Report:
    """Import the shop's SQLite file. Returns the report; raises ``ImportRefused`` (nothing done) or ``ImportAborted``
    (errors found, everything rolled back; its ``report`` says what). A report with mismatched counts was still
    committed (unless ``dry_run``): the rows left out are listed in its problems."""
    clock = time.monotonic()
    src, version = open_source(path)
    report = Report(path=str(path), schema=version, dry_run=dry_run)
    problems = Problems()
    try:
        extra = sorted({row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                       - set(SOURCE_TABLES) - {"sqlite_sequence", "sqlite_stat1"})
        for table in extra:
            if not table.startswith(("books_fts", "book_pages_fts")):
                problems.add("warning", table, None, "a table the importer does not know; not imported")
        targets = shop_models()
        with transaction.atomic():
            if replace:
                report.emptied = _empty(targets)
            else:
                occupied = _occupied(targets)
                if occupied:
                    raise ImportRefused(f"the target already holds shop data: {', '.join(occupied)}. Import into an empty database, "
                                        "or pass --replace to empty these tables first (in the same transaction as the import)")
            importer = Importer(src, problems, progress)
            importer.run()
            importer.search_vectors()
            report.checks = importer.verify()
            importer.settle_constraints()
            report.problems = problems.all()
            if report.errors:
                transaction.set_rollback(True)
            else:
                report.seconds = time.monotonic() - clock
                _summary_event(report)
                if dry_run:
                    transaction.set_rollback(True)
                else:
                    report.sequences = importer.reset_sequences(targets)
                    report.committed = True
    finally:
        src.close()
    report.seconds = time.monotonic() - clock
    if report.errors:
        raise ImportAborted(report)
    return report


def _summary_event(report: Report) -> None:
    """The one audit event of the import (the old trail came across as it was). Its id follows the imported ones
    directly: the sequences have not been moved yet, and in a dry run they never are."""
    from .audit import current_actor

    who = current_actor.get()
    next_id = (AuditEvent.objects.aggregate(top=models.Max("id"))["top"] or 0) + 1
    AuditEvent.objects.create(
        id=next_id, kind="import.sqlite", actor=who if getattr(who, "is_authenticated", False) else None,
        detail={"file": Path(report.path).name, "schema": report.schema, "replaced": bool(report.emptied),
                "rows": {c.table: c.imported for c in report.checks}, "warnings": sum(p.count for p in report.warnings),
                "mismatches": [c.table for c in report.mismatches], "seconds": round(report.seconds, 1)})
