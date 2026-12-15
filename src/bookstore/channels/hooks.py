"""The two places the rest of the shop tells the channels something happened, wired in ``apps.ready``:

- ``copy_changed``: an ``inventory.services.CHANGE_TRIGGERS`` callable, run after a copy's status, price or
  buyer-facing description changes (after the change commits). It queues the copy's sync.
- ``shipment_saved``: a ``post_save`` receiver on ``sales.Shipment``. ``sales.services.fulfil`` records a
  shipment with its carrier and tracking; for an order from Shopify, eBay or AbeBooks, the shipment is sent to
  that channel after the transaction commits.

Neither may break what triggered it: a till sale or a shipment is recorded whatever a channel does, so a
failure to queue is logged, and the reconcile run catches up.
"""

from __future__ import annotations

import logging

from django.db import transaction

from ..conf import current

log = logging.getLogger("bookstore.channels")


def copy_changed(copy_id: int, old_status: str | None, new_status: str | None) -> None:
    try:
        if not current().enabled_channels:
            return
        from .tasks import sync_copy

        sync_copy.delay(copy_id)
    except Exception:
        log.exception("could not queue the channel sync of copy %s (%s -> %s)", copy_id, old_status, new_status)


def shipment_saved(sender, instance, created: bool, **kwargs) -> None:
    if not created:
        return
    try:
        channel = instance.order.channel
        if channel not in ("shopify", "ebay", "abebooks") or not current().channel_enabled(channel):
            return
        shipment_id = instance.id

        def queue() -> None:
            try:
                from .tasks import push_fulfilment

                push_fulfilment.delay(shipment_id)
            except Exception:
                log.exception("could not queue the fulfilment of shipment %s", shipment_id)

        transaction.on_commit(queue)
    except Exception:
        log.exception("could not look at shipment %s", getattr(instance, "id", None))
