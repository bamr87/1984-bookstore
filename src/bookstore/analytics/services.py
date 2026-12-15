"""Analysis: what is in stock and what it is worth, what sells and what sits, and how clean the
catalog is. Every figure is a query over the live tables; the only estimates are the market values,
which the market app derives from the open market's prices and are labelled as such.

A sale is a line of an order that was placed and not cancelled, and has not come back: its order's
``placed_at`` is when it sold, and the line keeps the copy's cost at that moment, so a margin stays true
after a reprice. Every channel's orders count the same.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import connection
from django.utils import timezone

from ..core.errors import DomainError

BREAKDOWNS = ("subject", "author", "location", "condition", "decade", "binding", "publisher", "source")
PERIODS = {"day": "YYYY-MM-DD", "week": 'IYYY-"W"IW', "month": "YYYY-MM", "year": "YYYY"}   # a week is an ISO 8601 week
COPY_STATUSES = ("in_stock", "reserved", "sold", "withdrawn")
SCAN_STATUSES = ("pending", "review", "accepted", "rejected")
# Every sale that stands: the line of a placed order that was not cancelled, and whose copy did not come back.
SALES = """(SELECT ol.id, ol.book_id, ol.copy_id, ol.price_cents, ol.cost_cents, o.placed_at AS sold_at, o.channel
            FROM order_lines ol JOIN orders o ON o.id = ol.order_id
            WHERE o.placed_at IS NOT NULL AND o.status <> 'cancelled' AND ol.returned_at IS NULL)"""
_AGE_DAYS = "(EXTRACT(EPOCH FROM (now() - c.acquired_at)) / 86400.0)"


class AnalyticsError(DomainError):
    """A report was asked for in a way it cannot be made (an unknown breakdown or period)."""


def _rows(sql: str, params: list[Any] | tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with connection.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _one(sql: str, params: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any]:
    return _rows(sql, params)[0]


def summary() -> dict[str, Any]:
    """Stock, value, sales, intake, the market and catalog quality at a glance."""
    copies = {r["status"]: r["n"] for r in _rows("SELECT status, COUNT(*) AS n FROM copies GROUP BY status")}
    sales = _one(f"SELECT COUNT(*) AS units, COALESCE(SUM(price_cents), 0) AS revenue, COALESCE(SUM(price_cents - cost_cents), 0) AS margin, "
                 f"COUNT(cost_cents) AS costed FROM {SALES} s")
    stock = _one(f"SELECT COALESCE(SUM(c.price_cents), 0) AS retail, COALESCE(SUM(c.cost_cents), 0) AS cost, "
                 f"COUNT(*) FILTER (WHERE c.price_cents IS NULL) AS unpriced, AVG({_AGE_DAYS}) AS age FROM copies c WHERE c.status = 'in_stock'")
    scans = {r["status"]: r["n"] for r in _rows("SELECT status, COUNT(*) AS n FROM scans GROUP BY status")}
    valued = _one("SELECT COUNT(*) AS n, COALESCE(SUM(value_cents), 0) AS v, COUNT(*) FILTER (WHERE basis <> 'similar') AS priced, "
                  "COALESCE(SUM(total_cents), 0) AS t, MAX(base_cents) AS base FROM book_values")
    in_stock = _one("SELECT COALESCE(SUM(v.value_cents), 0) AS v, COALESCE(SUM(v.total_cents), 0) AS t FROM copies c "
                    "JOIN book_values v ON v.book_id = c.book_id WHERE c.status = 'in_stock'")
    return {
        "books": _one("SELECT COUNT(*) AS n FROM books")["n"],
        "authors": _one("SELECT COUNT(DISTINCT author_id) AS n FROM book_authors")["n"],
        "copies": {s: copies.get(s, 0) for s in COPY_STATUSES},
        "stock_value": {"retail_cents": int(stock["retail"]), "cost_cents": int(stock["cost"]), "unpriced_copies": stock["unpriced"]},
        "average_days_in_stock": round(float(stock["age"]), 1) if stock["age"] is not None else None,
        "sales": {"units": sales["units"], "revenue_cents": int(sales["revenue"]), "margin_cents": int(sales["margin"]),
                  "units_with_cost": sales["costed"]},
        "scans": {s: scans.get(s, 0) for s in SCAN_STATUSES},
        "market": {"books_valued": valued["n"], "priced_by_market": valued["priced"], "value_cents": int(valued["v"]),
                   "base_cents": valued["base"] or 0, "total_cents": int(valued["t"]),
                   "in_stock_value_cents": int(in_stock["v"]), "in_stock_total_cents": int(in_stock["t"])},
        "quality": quality(),
    }


def quality() -> dict[str, int]:
    """Catalog gaps a person can close: each is a count of books (or copies) missing something."""
    row = _one(
        """SELECT
             (SELECT COUNT(*) FROM books WHERE isbn13 IS NULL) AS no_isbn,
             (SELECT COUNT(*) FROM books WHERE NOT verified) AS unverified,
             (SELECT COUNT(*) FROM books b WHERE NOT EXISTS (SELECT 1 FROM book_authors ba WHERE ba.book_id = b.id)) AS no_author,
             (SELECT COUNT(*) FROM books b WHERE NOT EXISTS (SELECT 1 FROM book_subjects bs WHERE bs.book_id = b.id)) AS no_subjects,
             (SELECT COUNT(*) FROM books WHERE COALESCE(cover_url, '') = '') AS no_cover,
             (SELECT COUNT(*) FROM copies WHERE status = 'in_stock' AND price_cents IS NULL) AS in_stock_unpriced,
             (SELECT COUNT(*) FROM copies WHERE status = 'in_stock' AND location_id IS NULL) AS in_stock_unshelved,
             (SELECT COUNT(*) FROM books b WHERE NOT EXISTS
                (SELECT 1 FROM book_values v WHERE v.book_id = b.id AND v.basis <> 'similar')) AS no_market_price""")
    return {k: int(v) for k, v in row.items()}


def breakdown(by: str, *, limit: int = 25) -> list[dict[str, Any]]:
    """Titles, in-stock copies, stock value, units sold and estimated market value, grouped by one dimension.
    The market value is of one copy of each title; for location and condition, of the copies in stock."""
    if by not in BREAKDOWNS:
        raise AnalyticsError(f"breakdown by one of: {', '.join(BREAKDOWNS)}")
    if by in ("location", "condition"):
        # Properties of copies, not books: group the copies themselves.
        key = "COALESCE(l.path, '(unshelved)')" if by == "location" else "c.condition"
        sql = f"""SELECT {key} AS k,
                         COUNT(DISTINCT c.book_id) FILTER (WHERE c.status = 'in_stock') AS titles,
                         COUNT(*) FILTER (WHERE c.status = 'in_stock') AS in_stock,
                         COALESCE(SUM(c.price_cents) FILTER (WHERE c.status = 'in_stock'), 0) AS retail_cents,
                         COUNT(*) FILTER (WHERE c.status = 'sold') AS sold,
                         COALESCE(SUM(v.value_cents) FILTER (WHERE c.status = 'in_stock'), 0) AS value_cents,
                         COALESCE(SUM(v.total_cents) FILTER (WHERE c.status = 'in_stock'), 0) AS total_cents
                  FROM copies c LEFT JOIN locations l ON l.id = c.location_id LEFT JOIN book_values v ON v.book_id = c.book_id
                  GROUP BY 1 ORDER BY in_stock DESC, sold DESC, k LIMIT %s"""
    else:
        key, join = {
            "subject": ("s.name", "JOIN book_subjects bs ON bs.book_id = b.id JOIN subjects s ON s.id = bs.subject_id"),
            "author": ("a.name", "JOIN book_authors ba ON ba.book_id = b.id JOIN authors a ON a.id = ba.author_id"),
            "decade": ("COALESCE(((b.published_year / 10) * 10)::text || 's', '(unknown)')", ""),
            "binding": ("COALESCE(b.binding, '(unknown)')", ""),
            "publisher": ("COALESCE(NULLIF(BTRIM(b.publisher), ''), '(unknown)')", ""),
            "source": ("b.source", ""),
        }[by]
        sql = f"""WITH grp AS (SELECT DISTINCT {key} AS k, b.id AS book_id FROM books b {join}),
                       stock AS (SELECT book_id, COUNT(*) AS n, COALESCE(SUM(price_cents), 0) AS v
                                 FROM copies WHERE status = 'in_stock' GROUP BY book_id),
                       sold AS (SELECT book_id, COUNT(*) AS n FROM {SALES} s GROUP BY book_id)
                  SELECT g.k AS k, COUNT(*) AS titles, COALESCE(SUM(st.n), 0) AS in_stock,
                         COALESCE(SUM(st.v), 0) AS retail_cents, COALESCE(SUM(so.n), 0) AS sold,
                         COALESCE(SUM(bv.value_cents), 0) AS value_cents, COALESCE(SUM(bv.total_cents), 0) AS total_cents
                  FROM grp g LEFT JOIN stock st ON st.book_id = g.book_id LEFT JOIN sold so ON so.book_id = g.book_id
                       LEFT JOIN book_values bv ON bv.book_id = g.book_id
                  GROUP BY g.k ORDER BY in_stock DESC, titles DESC, g.k LIMIT %s"""
    return [{"key": r["k"], "titles": int(r["titles"]), "in_stock": int(r["in_stock"]), "retail_cents": int(r["retail_cents"]),
             "sold": int(r["sold"]), "value_cents": int(r["value_cents"]), "total_cents": int(r["total_cents"])}
            for r in _rows(sql, [limit])]


def sales_by_period(*, period: str = "month", limit: int = 24) -> list[dict[str, Any]]:
    """Units, revenue and margin (of the lines with a cost) per day, ISO week, month or year, oldest first:
    the latest ``limit`` periods with a sale, in the shop's time zone."""
    fmt = PERIODS.get(period)
    if fmt is None:
        raise AnalyticsError(f"period is one of: {', '.join(PERIODS)}")
    rows = _rows(
        f"""SELECT to_char(s.sold_at AT TIME ZONE %s, '{fmt}') AS period, COUNT(*) AS units, SUM(s.price_cents) AS revenue_cents,
                   SUM(s.price_cents - s.cost_cents) AS margin_cents
            FROM {SALES} s GROUP BY 1 ORDER BY 1 DESC LIMIT %s""",
        [settings.TIME_ZONE, limit],
    )
    return [{"period": r["period"], "units": r["units"], "revenue_cents": int(r["revenue_cents"]),
             "margin_cents": None if r["margin_cents"] is None else int(r["margin_cents"])} for r in reversed(rows)]


def aging(*, buckets: tuple[int, ...] = (30, 90, 180, 365)) -> list[dict[str, Any]]:
    """In-stock copies by how long they have sat."""
    edges = [0, *buckets]
    columns, params, labels = [], [], []
    for i, low in enumerate(edges):
        high = edges[i + 1] if i + 1 < len(edges) else None
        labels.append(f"{low}-{high} days" if high is not None else f"{low}+ days")
        cond = f"{_AGE_DAYS} >= %s" + (f" AND {_AGE_DAYS} < %s" if high is not None else "")
        columns.append(f"COUNT(*) FILTER (WHERE {cond}) AS n{i}, COALESCE(SUM(c.price_cents) FILTER (WHERE {cond}), 0) AS v{i}")
        bounds = [low, high] if high is not None else [low]
        params += bounds * 2
    row = _one(f"SELECT {', '.join(columns)} FROM copies c WHERE c.status = 'in_stock'", params)
    return [{"bucket": label, "copies": row[f"n{i}"], "retail_cents": int(row[f"v{i}"])} for i, label in enumerate(labels)]


def top_sellers(*, limit: int = 10, days: int | None = None) -> list[dict[str, Any]]:
    """The books that sold the most copies (in the last ``days``, or ever), then the most money."""
    since = timezone.now() - timedelta(days=days) if days else None
    rows = _rows(
        f"""SELECT b.id AS book_id, b.title, COUNT(*) AS units, SUM(s.price_cents) AS revenue_cents
            FROM {SALES} s JOIN books b ON b.id = s.book_id WHERE (%s::timestamptz IS NULL OR s.sold_at >= %s::timestamptz)
            GROUP BY b.id, b.title ORDER BY units DESC, revenue_cents DESC, b.id LIMIT %s""",
        [since, since, limit],
    )
    return [{**r, "revenue_cents": int(r["revenue_cents"])} for r in rows]


def slow_movers(*, days: int = 180, limit: int = 25) -> list[dict[str, Any]]:
    """In-stock copies older than ``days``, oldest first: candidates for a markdown or the bargain cart."""
    return _rows(
        f"""SELECT c.sku, c.book_id, b.title, c.price_cents, c.acquired_at, l.path AS location, FLOOR({_AGE_DAYS})::int AS days
            FROM copies c JOIN books b ON b.id = c.book_id LEFT JOIN locations l ON l.id = c.location_id
            WHERE c.status = 'in_stock' AND c.acquired_at <= now() - make_interval(days => %s)
            ORDER BY c.acquired_at, c.id LIMIT %s""",
        [days, limit],
    )


def sell_through(*, limit: int = 25) -> list[dict[str, Any]]:
    """Per subject: sold / (sold + in stock). Which sections earn their shelf space."""
    rows = _rows(
        """SELECT s.name AS subject, COUNT(*) FILTER (WHERE c.status = 'sold') AS sold, COUNT(*) FILTER (WHERE c.status = 'in_stock') AS in_stock
           FROM copies c JOIN book_subjects bs ON bs.book_id = c.book_id JOIN subjects s ON s.id = bs.subject_id
           GROUP BY s.id, s.name HAVING COUNT(*) FILTER (WHERE c.status IN ('sold', 'in_stock')) > 0
           ORDER BY sold DESC, in_stock DESC, s.name LIMIT %s""",
        [limit],
    )
    return [{**r, "rate": round(r["sold"] / (r["sold"] + r["in_stock"]), 3)} for r in rows]
