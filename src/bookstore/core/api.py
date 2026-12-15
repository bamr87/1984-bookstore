"""Helpers every API module uses, so the conventions hold in one place (UPS-BE-01..03): ids go out as
strings, datetimes as ISO-8601 UTC with a ``Z``, lists as ``{items, next_cursor}``, money comes in as text
("3.50") and goes out as ``*_cents`` integers."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable

from rest_framework.request import Request

from .audit import current_actor, iso
from .errors import ApiError
from .money import parse as parse_money

ID_KEYS = {"id", "book_id", "copy_id", "scan_id", "parent_id", "location_id", "collection_id", "sale_id", "text_id", "page_row_id",
           "order_id", "line_id", "payment_id", "refund_id", "customer_id", "listing_id"}

# A cover kept locally is served from /covers/: the library app sets this to its localizer at startup.
cover_localizer: Callable[[Any], Any] = lambda url: url


def out(value: Any) -> Any:
    """Ids become strings, datetimes ISO text (UPS-BE-02); a cover kept locally is served from /covers/."""
    if isinstance(value, dict):
        return {k: (str(v) if k in ID_KEYS and isinstance(v, int) and not isinstance(v, bool)
                    else cover_localizer(v) if k == "cover_url" else out(v))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [out(v) for v in value]
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def page(items: list[dict[str, Any]], limit: int, key: str = "id") -> dict[str, Any]:
    """A page of a list ordered by ``key``; the cursor is the last item's key."""
    next_cursor = str(items[-1][key]) if len(items) == limit and items else None
    return {"items": out(items), "next_cursor": next_cursor}


def cursor(value: str | None) -> int:
    if not value:
        return 0
    if not value.isdigit():
        raise ApiError(400, "request.bad_cursor", "cursor is not one this API issued")
    return int(value)


def limit(request: Request, default: int = 50, maximum: int = 200) -> int:
    raw = request.query_params.get("limit")
    if raw is None:
        return default
    if not raw.isdigit() or not 1 <= int(raw) <= maximum:
        raise ApiError(422, "request.invalid", f"limit must be between 1 and {maximum}", [{"field": "limit", "code": "invalid", "message": "out of range"}])
    return int(raw)


def money(value: str | None, field: str) -> int | None:
    try:
        return parse_money(value)
    except ValueError as exc:
        raise ApiError(422, "request.invalid", str(exc), [{"field": field, "code": "invalid", "message": str(exc)}]) from exc


def flag(request: Request, name: str) -> bool | None:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    return raw.lower() in ("1", "true", "yes", "on")


def acting(request: Request) -> None:
    """Record who is acting for the audit trail (called by views that change things)."""
    if getattr(request, "user", None) is not None and request.user.is_authenticated:
        current_actor.set(request.user)
