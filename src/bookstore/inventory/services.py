"""Stock: physical copies of catalogued books, where they are, what they cost and sell for, and every
movement in the audit trail.

A copy has a SKU (``<book id>-<n>``, printable on a shelf label), a condition, a status
(in_stock -> reserved -> sold, or withdrawn) and a location. Every change locks the copy's row first
(``select_for_update``): the till, the web store and the marketplaces can all reach for the same book.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..core.audit import as_dict, log_event
from ..core.errors import DomainError
from ..core.models import AuditEvent
from .models import Condition, Copy, Location, Status

STATUSES = tuple(Status.values)
CONDITIONS = tuple(Condition.values)
COPY_COLUMNS = (
    "id", "book_id", "sku", "condition", "status", "location_id", "cost_cents", "price_cents", "acquired_at", "sold_at", "notes",
    "condition_notes", "jacket_condition", "first_edition", "signed", "weight_grams", "held_until", "updated_at",
)
CHANGE_TRIGGERS: list = []   # callables(copy_id, old_status, new_status) run after commit: the sales channels' delisting hook


class InventoryError(DomainError):
    """A stock rule was broken (selling a sold copy, an unknown SKU, a negative price)."""


class OrganizeError(DomainError):
    """A location or collection rule was broken."""


# -- locations -------------------------------------------------------------------------------------
def clean_path(path: str) -> str:
    parts = [" ".join(p.split()) for p in re.split(r"[/>]", path or "") if p.strip()]
    if not parts:
        raise OrganizeError("a location needs a name")
    return "/".join(parts)


def ensure_location(path: str) -> int:
    """The id of a location path, creating it and its parents as needed."""
    path = clean_path(path)
    found = Location.objects.filter(path__iexact=path).values_list("id", flat=True).first()
    if found:
        return found
    parent_id = None
    parts = path.split("/")
    with transaction.atomic():
        for depth in range(1, len(parts) + 1):
            sub = "/".join(parts[:depth])
            existing = Location.objects.filter(path__iexact=sub).values_list("id", flat=True).first()
            if existing:
                parent_id = existing
                continue
            try:
                with transaction.atomic():
                    parent_id = Location.objects.create(path=sub, name=parts[depth - 1], parent_id=parent_id).id
            except IntegrityError:   # another request made it a moment ago
                parent_id = Location.objects.get(path__iexact=sub).id
    assert parent_id is not None
    return parent_id


def location_path(location_id: int | None) -> str | None:
    if location_id is None:
        return None
    return Location.objects.filter(id=location_id).values_list("path", flat=True).first()


def locations() -> list[dict[str, Any]]:
    """Every location with its own and its subtree's in-stock copy counts, in path order."""
    rows = list(Location.objects.annotate(here=Count("copies", filter=Q(copies__status__in=("in_stock", "reserved"))))
                .order_by("path").values("id", "path", "name", "parent_id", "here"))
    for loc in rows:
        prefix = loc["path"].lower() + "/"
        loc["in_stock"] = loc["here"] + sum(o["here"] for o in rows if o["path"].lower().startswith(prefix))
        loc["depth"] = loc["path"].count("/")
    return rows


# -- copies ----------------------------------------------------------------------------------------
def _check_condition(condition: str) -> str:
    condition = condition.strip().lower().replace(" ", "_").replace("-", "_")
    if condition not in CONDITIONS:
        raise InventoryError(f"condition must be one of: {', '.join(CONDITIONS)}")
    return condition


def _check_amount(cents: int | None, what: str) -> int | None:
    if cents is not None and cents < 0:
        raise InventoryError(f"{what} cannot be negative")
    return cents


def _when(value: str | datetime | None) -> datetime:
    if value is None:
        return timezone.now()
    if isinstance(value, datetime):
        return value
    parsed = parse_datetime(value) or (parse_datetime(value + "T00:00:00Z") if len(value) == 10 else None)
    if parsed is None:
        raise InventoryError(f"not a date and time: {value!r}")
    return parsed if parsed.tzinfo else timezone.make_aware(parsed, UTC)


def next_sku(book_id: int) -> str:
    n = Copy.objects.filter(book_id=book_id).count() + 1
    while True:
        sku = f"{book_id:06d}-{n:02d}"
        if not Copy.objects.filter(sku=sku).exists():
            return sku
        n += 1


def copy_dict(copy: Copy) -> dict[str, Any]:
    data = {column: getattr(copy, column) for column in COPY_COLUMNS}
    data["location"] = copy.location.path if copy.location_id else None
    data["title"] = copy.book.title
    data["hold_order_id"] = copy.hold_order_id
    return data


def _query():
    return Copy.objects.select_related("book", "location")


def _find(ref: int | str, *, lock: bool = False) -> Copy:
    query = _query().select_for_update(of=("self",)) if lock else _query()
    text = str(ref).strip()
    if text.isdigit():
        copy = query.filter(Q(id=int(text)) | Q(sku=text)).order_by("id").first()
    else:
        copy = query.filter(sku=text).first()
    if copy is None:
        raise InventoryError(f"no copy {ref}")
    return copy


def get_copy(ref: int | str) -> dict[str, Any]:
    """A copy by id or SKU."""
    return copy_dict(_find(ref))


def lock_copy(ref: int | str, allowed: tuple[str, ...], action: str) -> Copy:
    """The copy's row, locked for this transaction, if its status allows ``action``. Call inside ``atomic``."""
    copy = _find(ref, lock=True)
    if copy.status not in allowed:
        raise InventoryError(f"copy {copy.sku} is {copy.status}; cannot {action}")
    return copy


def set_status(copy: Copy, status: str, **fields: Any) -> None:
    """Change a locked copy's status and tell the channels after the transaction commits."""
    old = copy.status
    for key, value in fields.items():
        setattr(copy, key, value)
    copy.status = status
    copy.updated_at = timezone.now()
    copy.save(update_fields=["status", "updated_at", *fields])
    if old != status:
        copy_id = copy.id
        for trigger in CHANGE_TRIGGERS:
            transaction.on_commit(lambda t=trigger: t(copy_id, old, status))


def receive(
    book_id: int,
    *,
    quantity: int = 1,
    condition: str = "good",
    price_cents: int | None = None,
    cost_cents: int | None = None,
    location: str | None = None,
    notes: str | None = None,
    acquired_at: str | datetime | None = None,
    source: str | None = None,
    **details: Any,
) -> list[dict[str, Any]]:
    """Put ``quantity`` copies of a book into stock. Returns the new copies. ``details`` sets the buyer-facing
    fields (``condition_notes``, ``jacket_condition``, ``first_edition``, ``signed``, ``weight_grams``)."""
    from ..catalog.models import Book

    allowed = {"condition_notes", "jacket_condition", "first_edition", "signed", "weight_grams"}
    unknown = set(details) - allowed
    if unknown:
        raise InventoryError(f"cannot set: {', '.join(sorted(unknown))}")
    if details.get("jacket_condition"):
        details["jacket_condition"] = _check_condition(details["jacket_condition"])
    if not Book.objects.filter(id=book_id).exists():
        raise InventoryError(f"no book {book_id}")
    if not 1 <= quantity <= 500:
        raise InventoryError("quantity must be between 1 and 500")
    condition = _check_condition(condition)
    _check_amount(price_cents, "price")
    _check_amount(cost_cents, "cost")
    at = _when(acquired_at)
    created = []
    with transaction.atomic():
        Book.objects.select_for_update().filter(id=book_id).first()   # one receiver at a time per book: SKUs stay unique
        location_id = ensure_location(location) if location else None
        for _ in range(quantity):
            copy = Copy.objects.create(book_id=book_id, sku=next_sku(book_id), condition=condition, status=Status.IN_STOCK,
                                       location_id=location_id, cost_cents=cost_cents, price_cents=price_cents, acquired_at=at,
                                       notes=notes, **{k: v for k, v in details.items() if v is not None})
            log_event("copy.received", book_id=book_id, copy_id=copy.id, sku=copy.sku, condition=condition,
                      price_cents=price_cents, cost_cents=cost_cents, location=location, source=source)
            created.append(copy.id)
            for trigger in CHANGE_TRIGGERS:
                transaction.on_commit(lambda t=trigger, cid=copy.id: t(cid, None, Status.IN_STOCK))
    return [copy_dict(c) for c in _query().filter(id__in=created).order_by("id")]


def list_copies(
    *,
    book_id: int | None = None,
    status: str | None = None,
    location: str | None = None,
    after_id: int = 0,
    limit: int = 100,
) -> list[dict[str, Any]]:
    query = _query().filter(id__gt=after_id)
    if book_id is not None:
        query = query.filter(book_id=book_id)
    if status:
        if status not in STATUSES:
            raise InventoryError(f"status must be one of: {', '.join(STATUSES)}")
        query = query.filter(status=status)
    if location:
        path = location.strip("/")
        query = query.filter(Q(location__path__iexact=path) | Q(location__path__istartswith=path + "/"))
    return [copy_dict(c) for c in query.order_by("id")[:limit]]


def move(ref: int | str, location: str | None) -> dict[str, Any]:
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "move it")
        before = copy.location.path if copy.location_id else None
        location_id = ensure_location(location) if location else None
        Copy.objects.filter(id=copy.id).update(location_id=location_id, updated_at=timezone.now())
        log_event("copy.moved", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku, frm=before, to=location)
    return get_copy(copy.id)


def set_price(ref: int | str, price_cents: int | None) -> dict[str, Any]:
    _check_amount(price_cents, "price")
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "reprice it")
        Copy.objects.filter(id=copy.id).update(price_cents=price_cents, updated_at=timezone.now())
        log_event("copy.priced", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku, frm=copy.price_cents, to=price_cents)
        for trigger in CHANGE_TRIGGERS:
            transaction.on_commit(lambda t=trigger, cid=copy.id, s=copy.status: t(cid, s, s))
    return get_copy(copy.id)


def set_condition(ref: int | str, condition: str) -> dict[str, Any]:
    condition = _check_condition(condition)
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "regrade it")
        Copy.objects.filter(id=copy.id).update(condition=condition, updated_at=timezone.now())
        log_event("copy.graded", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku, frm=copy.condition, to=condition)
        for trigger in CHANGE_TRIGGERS:   # a listing shows the grade: the channels update it now, not at the next reconcile
            transaction.on_commit(lambda t=trigger, cid=copy.id, st=copy.status: t(cid, st, st))
    return get_copy(copy.id)


def describe(ref: int | str, **fields: Any) -> dict[str, Any]:
    """Change what a buyer sees about a copy: its condition notes, jacket, first edition, signed, weight; and the shop's notes."""
    allowed = {"condition_notes", "jacket_condition", "first_edition", "signed", "weight_grams", "notes"}
    unknown = set(fields) - allowed
    if unknown:
        raise InventoryError(f"cannot set: {', '.join(sorted(unknown))}")
    if fields.get("jacket_condition"):
        fields["jacket_condition"] = _check_condition(fields["jacket_condition"])
    if fields.get("weight_grams") is not None and not 0 < int(fields["weight_grams"]) < 50_000:
        raise InventoryError("weight must be between 1 and 50000 grams")
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "describe it")
        Copy.objects.filter(id=copy.id).update(**fields, updated_at=timezone.now())
        log_event("copy.described", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku, fields=sorted(fields))
        for trigger in CHANGE_TRIGGERS:
            transaction.on_commit(lambda t=trigger, cid=copy.id, s=copy.status: t(cid, s, s))
    return get_copy(copy.id)


def reserve(ref: int | str, note: str | None = None) -> dict[str, Any]:
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK,), "reserve it")
        set_status(copy, Status.RESERVED)
        log_event("copy.reserved", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku, note=note)
    return get_copy(copy.id)


def release(ref: int | str) -> dict[str, Any]:
    with transaction.atomic():
        copy = lock_copy(ref, (Status.RESERVED,), "release it")
        if copy.hold_order_id:
            raise InventoryError(f"copy {copy.sku} is held for order {copy.hold_order_id}; take it off the order instead")
        set_status(copy, Status.IN_STOCK)
        log_event("copy.released", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku)
    return get_copy(copy.id)


def sell(ref: int | str, *, price_cents: int | None = None, channel: str = "store", sold_at: str | datetime | None = None) -> dict[str, Any]:
    """Record a sale at ``price_cents`` (default: the copy's ticket price) as an order of one line."""
    from ..sales.services import quick_sale

    quick_sale(ref, price_cents=price_cents, channel=channel, sold_at=_when(sold_at))
    return get_copy(ref)


def return_sale(ref: int | str, *, restock: bool = True, reason: str = "") -> dict[str, Any]:
    """Undo the copy's sale: back in stock where it was (or withdrawn, when it came back damaged), and the
    money refunded on its order."""
    from ..sales.services import return_copy

    return_copy(ref, restock=restock, reason=reason)
    return get_copy(ref)


def withdraw(ref: int | str, reason: str) -> dict[str, Any]:
    """Take a copy out of stock for good (damaged, lost, donated, pulped)."""
    if not reason.strip():
        raise InventoryError("say why the copy is withdrawn")
    with transaction.atomic():
        copy = lock_copy(ref, (Status.IN_STOCK, Status.RESERVED), "withdraw it")
        if copy.hold_order_id:
            raise InventoryError(f"copy {copy.sku} is held for order {copy.hold_order_id}; take it off the order first")
        set_status(copy, Status.WITHDRAWN)
        log_event("copy.withdrawn", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku, reason=reason.strip())
    return get_copy(copy.id)


def history(*, book_id: int | None = None, copy: int | str | None = None, order_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
    query = AuditEvent.objects.select_related("actor")
    if book_id is not None:
        query = query.filter(book_id=book_id)
    if copy is not None:
        query = query.filter(copy_id=_find(copy).id)
    if order_id is not None:
        query = query.filter(order_id=order_id)
    return [as_dict(e) for e in query.order_by("-id")[:limit]]
