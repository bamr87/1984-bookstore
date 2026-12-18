"""Scheduled work for orders (Celery beat runs it; see CELERY_BEAT_SCHEDULE in settings)."""

from __future__ import annotations

import logging

from celery import shared_task

from . import services

log = logging.getLogger("bookstore.sales")


@shared_task(name="sales.release_expired_holds", ignore_result=True)
def release_expired_holds() -> dict[str, int]:
    """Copies held by till tickets and checkouts that were never finished go back on the shelf."""
    result = services.release_expired_holds()
    if result["released"] or result["flagged"]:
        log.info("expired holds", extra=result)
    return result
