"""Work the web store hands to the task worker (Celery), so a page or a webhook answers at once: the order
email, and the want list's emails. Without Redis (a laptop, the tests) a task runs as it is called.

Each task reads the database afresh and is safe to run twice: an order email names the state the order is
in, and a want-list entry is marked notified in the same transaction that sends its email.
"""

from __future__ import annotations

import logging
from smtplib import SMTPException

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from ..inventory.models import Copy, Status
from ..sales.models import Order
from . import emails
from .models import WantedBook

log = logging.getLogger("bookstore.storefront")
RETRY = {"autoretry_for": (SMTPException, OSError), "retry_backoff": 60, "retry_kwargs": {"max_retries": 6}}


@shared_task(name="storefront.order_email", ignore_result=True, **RETRY)
def order_email(order_id: int, kind: str) -> None:
    order = Order.objects.filter(id=order_id).first()
    if order is None or not order.email:
        return
    if kind == "confirmation":
        emails.order_confirmation(order)
    elif kind == "shipped":
        emails.order_shipped(order)
    log.info("order email sent", extra={"order_id": order_id, "kind": kind})


@shared_task(name="storefront.want_confirmation", ignore_result=True, **RETRY)
def want_confirmation(want_id: int) -> None:
    want = WantedBook.objects.select_related("book").filter(id=want_id, confirmed_at__isnull=True).first()
    if want is not None:
        emails.want_confirm(want, want.book.title)


@shared_task(name="storefront.notify_wanted", ignore_result=True, **RETRY)
def notify_wanted(copy_id: int) -> int:
    """A copy came into stock: email everyone who confirmed they want its book and has not been told yet.
    Each entry is told once; its row is locked while it is told, so two workers never send it twice."""
    from .public import listing, search

    copy = Copy.objects.filter(id=copy_id).values("book_id", "status", "price_cents").first()
    if copy is None or copy["status"] != Status.IN_STOCK or copy["price_cents"] is None:
        return 0
    book = listing(search.summary(copy["book_id"]))
    sent = 0
    waiting = list(WantedBook.objects.filter(book_id=copy["book_id"], confirmed_at__isnull=False, notified_at__isnull=True)
                   .values_list("id", flat=True))
    for want_id in waiting:
        with transaction.atomic():
            want = WantedBook.objects.select_for_update(skip_locked=True).filter(id=want_id, notified_at__isnull=True).first()
            if want is None:
                continue
            emails.want_available(want, book)
            want.notified_at = timezone.now()
            want.save(update_fields=["notified_at"])
            sent += 1
    if sent:
        log.info("want list told", extra={"book_id": copy["book_id"], "sent": sent})
    return sent
