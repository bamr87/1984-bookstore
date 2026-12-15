"""Writing the audit trail. Call ``log_event`` inside the transaction that makes the change, so the
event and the change commit or roll back together."""

from __future__ import annotations

import contextvars
from typing import Any

from .models import AuditEvent

# Who is acting: set by the API for each request and by the CLI for a named operator; None is the system.
current_actor: contextvars.ContextVar[Any] = contextvars.ContextVar("bookstore_actor", default=None)


def log_event(kind: str, *, book_id: int | None = None, copy_id: int | None = None, order_id: int | None = None,
              actor: Any = None, **detail: Any) -> int:
    """Append to the audit trail. Every change to stock, catalog or an order records one event."""
    who = actor if actor is not None else current_actor.get()
    event = AuditEvent.objects.create(
        kind=kind, book_id=book_id, copy_id=copy_id, order_id=order_id,
        actor=who if getattr(who, "is_authenticated", False) else None,
        detail={k: v for k, v in detail.items() if v is not None} or None,
    )
    return event.id


def as_dict(event: AuditEvent) -> dict[str, Any]:
    return {"id": event.id, "at": iso(event.at), "kind": event.kind, "book_id": event.book_id, "copy_id": event.copy_id,
            "order_id": event.order_id, "actor": getattr(event.actor, "email", None), "detail": event.detail or {}}


def iso(value) -> str | None:
    """A datetime as ISO-8601 UTC with a ``Z``, to the second (UPS-BE-02)."""
    if value is None:
        return None
    from datetime import UTC

    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
