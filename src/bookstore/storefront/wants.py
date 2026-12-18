"""The want list: "tell me when you have this book".

A guest gives an address and confirms it from the email that is sent to it (double opt-in), so nobody can
sign someone else up. A signed-in customer whose address is verified is on the list at once. When a copy
of the book comes into stock (``inventory.services.CHANGE_TRIGGERS``: received, returned, or let go by a
checkout that was never paid), a task emails each confirmed entry that has not been told, once. Every
email carries a link to come off the list.
"""

from __future__ import annotations

import logging
import secrets

from django.db import IntegrityError, transaction
from django.utils import timezone

from ..inventory.models import Status
from .models import WantedBook

log = logging.getLogger("bookstore.storefront")


class WantError(ValueError):
    """The address cannot go on the list; the message is for the visitor."""


def verified(user, email: str) -> bool:
    """Is ``email`` one of the signed-in user's verified addresses?"""
    if user is None or not user.is_authenticated:
        return False
    from allauth.account.models import EmailAddress

    return EmailAddress.objects.filter(user=user, email__iexact=email, verified=True).exists()


def want(book_id: int, email: str, *, user=None) -> tuple[WantedBook, bool]:
    """Put ``email`` on the book's list. Returns the entry and whether a confirmation email is to be sent
    (a new or still unconfirmed guest entry). An entry that was told already starts waiting again."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    email = (email or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError as exc:
        raise WantError("That does not look like an email address.") from exc
    trusted = verified(user, email)
    with transaction.atomic():
        entry = WantedBook.objects.select_for_update().filter(book_id=book_id, email__iexact=email).first()
        if entry is None:
            try:
                with transaction.atomic():
                    entry = WantedBook.objects.create(book_id=book_id, email=email, user=user if trusted else None,
                                                      token=secrets.token_urlsafe(32), confirmed_at=timezone.now() if trusted else None)
            except IntegrityError:
                entry = WantedBook.objects.select_for_update().get(book_id=book_id, email__iexact=email)
        changed = []
        if trusted and entry.confirmed_at is None:
            entry.confirmed_at, entry.user = timezone.now(), user
            changed += ["confirmed_at", "user"]
        if entry.notified_at is not None:
            entry.notified_at = None
            changed.append("notified_at")
        if changed:
            entry.save(update_fields=changed)
    return entry, entry.confirmed_at is None


def confirm(token: str) -> WantedBook | None:
    entry = WantedBook.objects.select_related("book").filter(token=token).first()
    if entry is not None and entry.confirmed_at is None:
        entry.confirmed_at = timezone.now()
        entry.save(update_fields=["confirmed_at"])
    return entry


def stop(token: str) -> WantedBook | None:
    entry = WantedBook.objects.select_related("book").filter(token=token).first()
    if entry is not None:
        entry.delete()
    return entry


def copy_changed(copy_id: int, old: str | None, new: str) -> None:
    """``inventory.services.CHANGE_TRIGGERS``, after the change commits: a copy now in stock tells the want
    list. Never raises: the stock change has happened, whatever becomes of the email."""
    if new != Status.IN_STOCK or old == Status.IN_STOCK:
        return
    try:
        from ..inventory.models import Copy
        from . import tasks

        book_id = Copy.objects.filter(id=copy_id).values_list("book_id", flat=True).first()
        if book_id and WantedBook.objects.filter(book_id=book_id, confirmed_at__isnull=False, notified_at__isnull=True).exists():
            tasks.notify_wanted.delay(copy_id)
    except Exception:   # noqa: BLE001
        log.exception("want list not told", extra={"copy_id": copy_id})
