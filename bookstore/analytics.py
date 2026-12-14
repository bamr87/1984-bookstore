"""Analysis: what is in stock and what it is worth, what sells and what sits, and how clean the
catalog is. Every figure is a query over the live tables; the only estimates are the market values,
which ``market.py`` derives from the open market's prices and are labelled as such.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

BREAKDOWNS = ("subject", "author", "location", "condition", "decade", "binding", "publisher", "source")


def summary(conn: sqlite3.Connection) -> dict[str, Any]:
    one = lambda sql, *p: conn.execute(sql, p).fetchone()[0]  # noqa: E731
    copies = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM copies GROUP BY status")}
    sales = conn.execute(
        "SELECT COUNT(*) AS units, COALESCE(SUM(price_cents),0) AS revenue, COALESCE(SUM(price_cents - cost_cents),0) AS margin, "
        "SUM(cost_cents IS NOT NULL) AS costed FROM sales WHERE returned_at IS NULL"
    ).fetchone()
    stock = conn.execute(
        "SELECT COALESCE(SUM(price_cents),0) AS retail, COALESCE(SUM(cost_cents),0) AS cost, SUM(price_cents IS NULL) AS unpriced, "
        "AVG(julianday('now') - julianday(acquired_at)) AS age FROM copies WHERE status = 'in_stock'"
    ).fetchone()
    scans = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM scans GROUP BY status")}
    valued = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(value_cents), 0) AS v, SUM(basis != 'similar') AS priced, "
                          "COALESCE(SUM(total_cents), 0) AS t, MAX(base_cents) AS base FROM book_values").fetchone()
    in_stock = conn.execute("SELECT COALESCE(SUM(v.value_cents), 0) AS v, COALESCE(SUM(v.total_cents), 0) AS t FROM copies c "
                            "JOIN book_values v ON v.book_id = c.book_id WHERE c.status = 'in_stock'").fetchone()
    return {
        "books": one("SELECT COUNT(*) FROM books"),
        "authors": one("SELECT COUNT(DISTINCT author_id) FROM book_authors"),
        "copies": {s: copies.get(s, 0) for s in ("in_stock", "reserved", "sold", "withdrawn")},
        "stock_value": {"retail_cents": stock["retail"], "cost_cents": stock["cost"], "unpriced_copies": stock["unpriced"] or 0},
        "average_days_in_stock": round(stock["age"], 1) if stock["age"] is not None else None,
        "sales": {"units": sales["units"], "revenue_cents": sales["revenue"], "margin_cents": sales["margin"], "units_with_cost": sales["costed"] or 0},
        "scans": {s: scans.get(s, 0) for s in ("pending", "review", "accepted", "rejected")},
        "market": {"books_valued": valued["n"], "priced_by_market": valued["priced"] or 0, "value_cents": valued["v"],
                   "base_cents": valued["base"] or 0, "total_cents": valued["t"],
                   "in_stock_value_cents": in_stock["v"], "in_stock_total_cents": in_stock["t"]},
        "quality": quality(conn),
    }


def quality(conn: sqlite3.Connection) -> dict[str, int]:
    """Catalog gaps a person can close: each is a count of books missing something."""
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "no_isbn": one("SELECT COUNT(*) FROM books WHERE isbn13 IS NULL"),
        "unverified": one("SELECT COUNT(*) FROM books WHERE verified = 0"),
        "no_author": one("SELECT COUNT(*) FROM books b WHERE NOT EXISTS (SELECT 1 FROM book_authors ba WHERE ba.book_id = b.id)"),
        "no_subjects": one("SELECT COUNT(*) FROM books b WHERE NOT EXISTS (SELECT 1 FROM book_subjects bs WHERE bs.book_id = b.id)"),
        "no_cover": one("SELECT COUNT(*) FROM books WHERE cover_url IS NULL"),
        "in_stock_unpriced": one("SELECT COUNT(*) FROM copies WHERE status = 'in_stock' AND price_cents IS NULL"),
        "in_stock_unshelved": one("SELECT COUNT(*) FROM copies WHERE status = 'in_stock' AND location_id IS NULL"),
        "no_market_price": one("SELECT COUNT(*) FROM books b WHERE NOT EXISTS "
                               "(SELECT 1 FROM book_values v WHERE v.book_id = b.id AND v.basis != 'similar')"),
    }


def breakdown(conn: sqlite3.Connection, by: str, *, limit: int = 25) -> list[dict[str, Any]]:
    """Titles, in-stock copies, stock value, units sold and estimated market value, grouped by one dimension.
    The market value is of one copy of each title; for location and condition, of the copies in stock."""
    if by not in BREAKDOWNS:
        raise ValueError(f"breakdown by one of: {', '.join(BREAKDOWNS)}")
    if by in ("location", "condition"):
        # Properties of copies, not books: group the copies themselves.
        key = "COALESCE(l.path, '(unshelved)')" if by == "location" else "c.condition"
        sql = f"""SELECT {key} AS k,
                         COUNT(DISTINCT CASE WHEN c.status = 'in_stock' THEN c.book_id END) AS titles,
                         SUM(c.status = 'in_stock') AS in_stock,
                         COALESCE(SUM(CASE WHEN c.status = 'in_stock' THEN c.price_cents END), 0) AS retail_cents,
                         SUM(c.status = 'sold') AS sold,
                         COALESCE(SUM(CASE WHEN c.status = 'in_stock' THEN v.value_cents END), 0) AS value_cents,
                         COALESCE(SUM(CASE WHEN c.status = 'in_stock' THEN v.total_cents END), 0) AS total_cents
                  FROM copies c LEFT JOIN locations l ON l.id = c.location_id LEFT JOIN book_values v ON v.book_id = c.book_id
                  GROUP BY k ORDER BY in_stock DESC, sold DESC, k LIMIT ?"""
    else:
        key, join = {
            "subject": ("s.name", "JOIN book_subjects bs ON bs.book_id = b.id JOIN subjects s ON s.id = bs.subject_id"),
            "author": ("a.name", "JOIN book_authors ba ON ba.book_id = b.id JOIN authors a ON a.id = ba.author_id"),
            "decade": ("COALESCE(((b.published_year / 10) * 10) || 's', '(unknown)')", ""),
            "binding": ("COALESCE(b.binding, '(unknown)')", ""),
            "publisher": ("COALESCE(b.publisher, '(unknown)')", ""),
            "source": ("b.source", ""),
        }[by]
        sql = f"""WITH grp AS (SELECT DISTINCT {key} AS k, b.id AS book_id FROM books b {join}),
                       stock AS (SELECT book_id, COUNT(*) AS n, COALESCE(SUM(price_cents), 0) AS v
                                 FROM copies WHERE status = 'in_stock' GROUP BY book_id),
                       sold AS (SELECT book_id, COUNT(*) AS n FROM sales WHERE returned_at IS NULL GROUP BY book_id)
                  SELECT g.k AS k, COUNT(*) AS titles, COALESCE(SUM(st.n), 0) AS in_stock,
                         COALESCE(SUM(st.v), 0) AS retail_cents, COALESCE(SUM(so.n), 0) AS sold,
                         COALESCE(SUM(bv.value_cents), 0) AS value_cents, COALESCE(SUM(bv.total_cents), 0) AS total_cents
                  FROM grp g LEFT JOIN stock st ON st.book_id = g.book_id LEFT JOIN sold so ON so.book_id = g.book_id
                       LEFT JOIN book_values bv ON bv.book_id = g.book_id
                  GROUP BY g.k ORDER BY in_stock DESC, titles DESC, g.k LIMIT ?"""
    rows = conn.execute(sql, (limit,)).fetchall()
    return [{"key": r["k"], "titles": r["titles"], "in_stock": r["in_stock"] or 0, "retail_cents": r["retail_cents"], "sold": r["sold"] or 0,
             "value_cents": r["value_cents"], "total_cents": r["total_cents"]} for r in rows]


def sales_by_period(conn: sqlite3.Connection, *, period: str = "month", limit: int = 24) -> list[dict[str, Any]]:
    fmt = {"day": "%Y-%m-%d", "week": "%Y-W%W", "month": "%Y-%m", "year": "%Y"}.get(period)
    if fmt is None:
        raise ValueError("period is one of: day, week, month, year")
    rows = conn.execute(
        f"""SELECT strftime('{fmt}', sold_at) AS period, COUNT(*) AS units, SUM(price_cents) AS revenue_cents,
                   SUM(price_cents - cost_cents) AS margin_cents
            FROM sales WHERE returned_at IS NULL GROUP BY period ORDER BY period DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def aging(conn: sqlite3.Connection, *, buckets: tuple[int, ...] = (30, 90, 180, 365)) -> list[dict[str, Any]]:
    """In-stock copies by how long they have sat."""
    edges = [0, *buckets]
    out = []
    for i, low in enumerate(edges):
        high = edges[i + 1] if i + 1 < len(edges) else None
        label = f"{low}-{high} days" if high is not None else f"{low}+ days"
        cond = "age >= ?" + (" AND age < ?" if high is not None else "")
        params = (low, high) if high is not None else (low,)
        row = conn.execute(
            f"""SELECT COUNT(*) AS copies, COALESCE(SUM(price_cents),0) AS retail_cents FROM
                (SELECT price_cents, julianday('now') - julianday(acquired_at) AS age FROM copies WHERE status = 'in_stock')
                WHERE {cond}""", params).fetchone()
        out.append({"bucket": label, "copies": row["copies"], "retail_cents": row["retail_cents"]})
    return out


def top_sellers(conn: sqlite3.Connection, *, limit: int = 10, days: int | None = None) -> list[dict[str, Any]]:
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ") if days else "0000"
    rows = conn.execute(
        """SELECT b.id AS book_id, b.title, COUNT(*) AS units, SUM(s.price_cents) AS revenue_cents
           FROM sales s JOIN books b ON b.id = s.book_id WHERE s.returned_at IS NULL AND s.sold_at >= ?
           GROUP BY b.id ORDER BY units DESC, revenue_cents DESC LIMIT ?""",
        (since, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def slow_movers(conn: sqlite3.Connection, *, days: int = 180, limit: int = 25) -> list[dict[str, Any]]:
    """In-stock copies older than ``days``, oldest first: candidates for a markdown or the bargain cart."""
    rows = conn.execute(
        """SELECT c.sku, c.book_id, b.title, c.price_cents, c.acquired_at, l.path AS location,
                  CAST(julianday('now') - julianday(c.acquired_at) AS INTEGER) AS days
           FROM copies c JOIN books b ON b.id = c.book_id LEFT JOIN locations l ON l.id = c.location_id
           WHERE c.status = 'in_stock' AND julianday('now') - julianday(c.acquired_at) >= ?
           ORDER BY c.acquired_at LIMIT ?""",
        (days, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def sell_through(conn: sqlite3.Connection, *, limit: int = 25) -> list[dict[str, Any]]:
    """Per subject: sold / (sold + in stock). Which sections earn their shelf space."""
    rows = conn.execute(
        """SELECT s.name AS subject,
                  SUM(c.status = 'sold') AS sold, SUM(c.status = 'in_stock') AS in_stock
           FROM copies c JOIN book_subjects bs ON bs.book_id = c.book_id JOIN subjects s ON s.id = bs.subject_id
           GROUP BY s.id HAVING sold + in_stock > 0 ORDER BY sold DESC, in_stock DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [{**dict(r), "rate": round(r["sold"] / (r["sold"] + r["in_stock"]), 3)} for r in rows]
