"""The channels' background work (Celery; in-process without Redis, as in tests). Beat runs the periodic
ones (see CELERY_BEAT_SCHEDULE in settings): orders polled every 5 minutes, and a reconcile of every channel
every 15 (which sends Biblio's file when something changed). A change to a copy queues Biblio's file within
a minute.

A copy's sync retries with backoff (1, 2, 4 ... 60 minutes) while a channel is unreachable; after the last
try the reconcile run takes over. Run in-process (no worker), a failure is not retried in place, so a till
sale never waits on a channel that is down: the reconcile run finishes it.
"""

from __future__ import annotations

import logging

from celery import shared_task
from celery.exceptions import MaxRetriesExceededError
from django.core.cache import cache

from ..conf import current
from . import services
from .http import ProviderError, TransientError

log = logging.getLogger("bookstore.channels")
MAX_RETRIES = 8


def backoff(retries: int) -> int:
    return min(60 * 2 ** retries, 3600)


def _retry(task, reason: str, **kwargs) -> None:
    if task.request.is_eager:
        log.warning("%s: %s; the reconcile run will finish it", task.name, reason)
        return
    try:
        raise task.retry(countdown=backoff(task.request.retries), max_retries=MAX_RETRIES, **kwargs)
    except MaxRetriesExceededError:
        log.error("%s gave up after %s tries: %s; the reconcile run will finish it", task.name, MAX_RETRIES, reason)


@shared_task(bind=True, name="channels.sync_copy", ignore_result=True, acks_late=True)
def sync_copy(self, copy_id: int, channels: list[str] | None = None) -> dict[str, str]:
    """One copy on every channel that is on: listed, updated or ended."""
    try:
        outcome = services.sync_copy(copy_id, channels)
    except TransientError as exc:   # another worker holds the copy
        _retry(self, str(exc), args=[copy_id], kwargs={"channels": channels})
        return {}
    again = [channel for channel, result in outcome.items() if result == "retry"]
    if again:
        _retry(self, f"copy {copy_id} on {', '.join(again)}", args=[copy_id], kwargs={"channels": again})
    return outcome


@shared_task(name="channels.sync_all", ignore_result=True)
def sync_all(channel: str) -> dict[str, int]:
    return services.sync_all(channel)


@shared_task(name="channels.reconcile", ignore_result=True)
def reconcile(channel: str) -> dict[str, int]:
    return services.reconcile(channel)


@shared_task(name="channels.reconcile_all", ignore_result=True)
def reconcile_all() -> dict[str, dict[str, int]]:
    """Every channel that is on, one after another (a failing channel is logged and the next goes on); then
    webhooks that failed or were never picked up are tried again."""
    report: dict[str, dict[str, int]] = {}
    for channel in current().enabled_channels:
        try:
            report[channel] = services.reconcile(channel)
        except Exception:
            log.exception("reconcile of %s failed", channel)
            report[channel] = {"failed": 1}
    for event_id in services.unprocessed_webhooks():
        process_webhook.delay(event_id)
    return report


@shared_task(name="channels.poll_orders", ignore_result=True)
def poll_orders() -> dict[str, dict[str, int]]:
    report: dict[str, dict[str, int]] = {}
    for channel in ("ebay", "abebooks"):
        if current().channel_enabled(channel):
            try:
                report[channel] = services.poll_orders(channel)
            except Exception:
                log.exception("polling %s orders failed", channel)
                report[channel] = {"failed": 1}
    return report


@shared_task(bind=True, name="channels.upload_biblio", ignore_result=True)
def upload_biblio(self, purge: bool = False) -> dict[str, int]:
    """Send Biblio's file. A failure is kept on the run (``bookstore channels status`` shows it) and every
    listing stays as it was for the next file; an unreachable server is tried again with backoff."""
    cache.delete(BIBLIO_PENDING)
    if not current().biblio_enabled:
        return {}
    try:
        return services.upload_biblio(purge=purge)
    except TransientError as exc:
        _retry(self, str(exc), kwargs={"purge": purge})
    except ProviderError as exc:
        log.error("Biblio's file was not sent: %s", exc)
    return {"failed": 1}


BIBLIO_PENDING = "channels:biblio:upload-queued"


def queue_biblio_upload(delay: int = 60) -> None:
    """Send Biblio's file soon, once for every change in the next minute (a sale is not a file each)."""
    if cache.add(BIBLIO_PENDING, 1, timeout=delay * 5):
        upload_biblio.apply_async(countdown=delay)


@shared_task(bind=True, name="channels.process_webhook", ignore_result=True, acks_late=True)
def process_webhook(self, event_id: int) -> str:
    try:
        return services.process_webhook(event_id)
    except TransientError as exc:
        _retry(self, str(exc), args=[event_id])
        return "retry"


@shared_task(bind=True, name="channels.push_fulfilment", ignore_result=True, acks_late=True)
def push_fulfilment(self, shipment_id: int) -> str:
    try:
        return services.push_fulfilment(shipment_id)
    except TransientError as exc:
        _retry(self, str(exc), args=[shipment_id])
        return "retry"
