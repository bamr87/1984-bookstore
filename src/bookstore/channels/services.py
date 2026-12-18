"""The sales channels' work: keep every channel's listings in step with the shop's stock, bring their orders
in as ``sales.Order``s, and send shipments back.

**A copy sold anywhere is withdrawn everywhere.** Every change to a copy's status, price or description runs
``sync_copy`` (a ``CHANGE_TRIGGERS`` hook, after the change commits, as a task). It reads the copy as it is
*now* and, for each channel that is on, lists or updates it when it may be listed (``content.unlistable``)
and ends its listing at once when it may not. Calls for one copy are serialised by a Postgres advisory
lock, so a slow listing call can never land after the call that ended it. Ending is the urgent direction:
a failure is recorded on the listing and retried with backoff, and the reconcile run (every 15 minutes)
finishes whatever is left and ends any listing a channel still shows for a copy that has gone.

**Orders.** A channel's order becomes an order through ``sales.services``, the same steps as the till:
open (with the channel's id) -> a line per SKU -> the channel's shipping, tax and discount -> its payment ->
placed. A copy that had already gone is not silently dropped: the order is made with the lines that could
be taken and flagged naming the SKU, for a person to cancel on the channel. An order is unique per channel
and id, so importing it again (a webhook delivered twice, a poll that overlaps) changes nothing.

Stock and orders change only through ``inventory.services`` and ``sales.services``, which lock the rows and
write the audit trail; this module writes only its own tables.
"""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Iterator

from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Max
from django.utils import timezone

from ..conf import SALES_CHANNELS, current
from ..core.audit import iso, log_event
from ..core.errors import DomainError
from ..core.logs import redact
from ..inventory.models import Copy, Status
from ..sales import services as sales
from ..sales.models import Channel, Fulfilment, Order, OrderStatus, Shipment
from . import feeds
from .base import Adapter, ChannelOrder
from .content import item_for, unlistable
from .http import ProviderError, TransientError
from .models import ChannelSync, Listing, ListingStatus, SyncKind, WebhookEvent

log = logging.getLogger("bookstore.channels")
LOCK_NAMESPACE = 19840   # pg advisory locks: (namespace, copy id)
ERROR_BACKOFF_CAP = timedelta(hours=24)


class ChannelsError(DomainError):
    """A sales-channel rule was broken (a channel that is not configured, an order without lines)."""


# -- the channels ----------------------------------------------------------------------------------
def adapter(channel: str) -> Adapter:
    if channel == "shopify":
        from .shopify import Shopify
        return Shopify()
    if channel == "ebay":
        from .ebay import Ebay
        return Ebay()
    if channel == "abebooks":
        from .abebooks import AbeBooks
        return AbeBooks()
    if channel == "biblio":
        from .biblio import Biblio
        return Biblio()
    raise ChannelsError(f"channel must be one of: {', '.join(SALES_CHANNELS)}")


def check_channel(channel: str) -> str:
    if channel not in SALES_CHANNELS:
        raise ChannelsError(f"channel must be one of: {', '.join(SALES_CHANNELS)}")
    return channel


def require_enabled(channel: str) -> str:
    check_channel(channel)
    settings = current()
    if channel in settings.channels_paused:
        raise ChannelsError(f"{channel} is paused (BOOKSTORE_CHANNELS_PAUSED)")
    missing = settings.channel_missing(channel)
    if missing:
        raise ChannelsError(f"{channel} is not configured: set {', '.join(missing)}")
    return channel


@contextlib.contextmanager
def copy_lock(copy_id: int, wait_seconds: float = 120.0) -> Iterator[None]:
    """One sync at a time per copy, across every worker: a Postgres session advisory lock (not held in a
    transaction, so a slow channel never keeps a row locked)."""
    from . import http

    deadline = timezone.now() + timedelta(seconds=wait_seconds)
    with connection.cursor() as cur:
        while True:
            cur.execute("SELECT pg_try_advisory_lock(%s, %s)", [LOCK_NAMESPACE, copy_id % 2**31])
            if cur.fetchone()[0]:
                break
            if timezone.now() >= deadline:
                raise TransientError("channels", f"copy {copy_id} is being synced by another worker")
            http.sleep(0.25)
    try:
        yield
    finally:
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s, %s)", [LOCK_NAMESPACE, copy_id % 2**31])


@contextlib.contextmanager
def run_log(channel: str, kind: str) -> Iterator[Counter]:
    """A ``ChannelSync`` row for one run: what it counted, and the error that stopped it."""
    run = ChannelSync.objects.create(channel=channel, kind=kind)
    counts: Counter = Counter()
    try:
        yield counts
    except Exception as exc:
        run.error = redact(str(exc))[:2000]
        raise
    finally:
        run.counts, run.finished_at = dict(counts), timezone.now()
        run.save(update_fields=["counts", "finished_at", "error"])


# -- listings --------------------------------------------------------------------------------------
def _load(copy_id: int) -> Copy | None:
    return Copy.objects.select_related("book").filter(id=copy_id).first()


def _listing(copy: Copy, channel: str) -> Listing:
    listing, _ = Listing.objects.get_or_create(copy=copy, channel=channel)
    return listing


def _save(listing: Listing, **fields: Any) -> None:
    for key, value in fields.items():
        setattr(listing, key, value)
    listing.updated_at = timezone.now()
    listing.save()


def _failed(listing: Listing, exc: ProviderError, want: str) -> None:
    detail = dict(listing.detail or {}, want=want)
    _save(listing, status=ListingStatus.ERROR, error=str(exc)[:2000], attempts=listing.attempts + 1, detail=detail)
    log.warning("%s listing of %s failed (%s): %s", listing.channel, listing.copy.sku, want, exc,
                extra={"channel": listing.channel, "sku": listing.copy.sku, "want": want})
    log_event("listing.failed", book_id=listing.copy.book_id, copy_id=listing.copy_id, sku=listing.copy.sku, channel=listing.channel,
              want=want, error=str(exc)[:500])


def due(listing: Listing, now: datetime | None = None) -> bool:
    """Whether a failed listing is worth another try now: an end always is (it is urgent); a listing that
    keeps failing waits longer each time (15 minutes, doubling, at most a day)."""
    if listing.status != ListingStatus.ERROR or (listing.detail or {}).get("want") == "ended":
        return True
    wait = min(timedelta(minutes=15) * 2 ** max(listing.attempts - 1, 0), ERROR_BACKOFF_CAP)
    return listing.updated_at + wait <= (now or timezone.now())


def sync_listing(channel: str, copy_id: int, copy: Copy | None = None) -> str:
    """Bring one copy's listing on one channel in step with the copy. Call holding ``copy_lock``. Returns
    what happened: listed, updated, unchanged, ended, queued (Biblio: the next file), skipped, retry (a
    transient failure, worth trying again soon) or error (the channel refused; recorded on the listing)."""
    copy = copy if copy is not None else _load(copy_id)
    listing = Listing.objects.select_related("copy").filter(copy_id=copy_id, channel=channel).first()
    reason = unlistable(copy)
    handler = adapter(channel)
    if reason is None:
        assert copy is not None
        item = item_for(copy)
        fingerprint = item.fingerprint()
        if listing is not None and listing.status == ListingStatus.ACTIVE and (listing.detail or {}).get("fingerprint") == fingerprint:
            return "unchanged"
        listing = listing or _listing(copy, channel)
        if handler.batch:
            _save(listing, status=ListingStatus.PENDING, detail=dict(listing.detail or {}, want="listed"))
            return "queued"
        try:
            result = handler.upsert(item, listing)
        except TransientError as exc:
            _failed(listing, exc, "listed")
            return "retry"
        except ProviderError as exc:
            _failed(listing, exc, "listed")
            return "error"
        except (KeyError, IndexError, TypeError, ValueError) as exc:   # an answer not shaped as documented
            _failed(listing, ProviderError(channel, f"unexpected answer: {type(exc).__name__}: {exc}"), "listed")
            return "error"
        was_live = (listing.detail or {}).get("live", False)
        detail = {**(listing.detail or {}), **result.detail, "fingerprint": fingerprint, "live": True, "want": None,
                  "generation": (listing.detail or {}).get("generation", 0) + (0 if was_live else 1)}
        _save(listing, status=ListingStatus.ACTIVE, external_id=result.external_id or listing.external_id,
              external_url=result.external_url or listing.external_url, price_cents=item.price_cents, last_synced_at=timezone.now(),
              error="", attempts=0, detail=detail)
        log_event("listing.updated" if was_live else "listing.listed", book_id=copy.book_id, copy_id=copy.id, sku=copy.sku,
                  channel=channel, price_cents=item.price_cents, external_id=listing.external_id)
        return "updated" if was_live else "listed"

    if listing is None or listing.status == ListingStatus.ENDED:
        return "skipped"
    never_sent = not listing.external_id and listing.attempts == 0 and listing.last_synced_at is None
    if never_sent and not (listing.detail or {}).get("live"):
        _save(listing, status=ListingStatus.ENDED, detail=dict(listing.detail or {}, want=None, ended=reason), error="")
        return "ended"
    if handler.batch:
        _save(listing, status=ListingStatus.PENDING, detail=dict(listing.detail or {}, want="ended", ended=reason))
        return "queued"
    try:
        result = handler.end(listing)
    except TransientError as exc:
        _failed(listing, exc, "ended")
        return "retry"
    except ProviderError as exc:
        _failed(listing, exc, "ended")
        return "error"
    except (KeyError, IndexError, TypeError, ValueError) as exc:   # an answer not shaped as documented
        _failed(listing, ProviderError(channel, f"unexpected answer: {type(exc).__name__}: {exc}"), "ended")
        return "error"
    _save(listing, status=ListingStatus.ENDED, last_synced_at=timezone.now(), error="", attempts=0,
          detail={**(listing.detail or {}), **result.detail, "live": False, "want": None, "ended": reason})
    log_event("listing.ended", book_id=listing.copy.book_id, copy_id=copy_id, sku=listing.copy.sku, channel=channel, reason=reason)
    return "ended"


def sync_copy(copy_id: int, channels: list[str] | tuple[str, ...] | None = None) -> dict[str, str]:
    """Every channel that is on, for one copy (the ``CHANGE_TRIGGERS`` hook runs this as a task). One
    channel failing never stops the others."""
    settings = current()
    names = [c for c in (channels or settings.enabled_channels) if settings.channel_enabled(c)]
    if not names:
        return {}
    outcome: dict[str, str] = {}
    with copy_lock(copy_id):
        copy = _load(copy_id)
        for name in names:
            try:
                outcome[name] = sync_listing(name, copy_id, copy)
            except Exception:   # a bug in one channel's code must not keep the others from ending a sold copy
                log.exception("sync of copy %s on %s failed", copy_id, name)
                outcome[name] = "retry"
    if outcome.get("biblio") == "queued":
        try:
            from .tasks import queue_biblio_upload

            queue_biblio_upload()
        except Exception:   # the file goes with the next scheduled upload
            log.exception("could not queue Biblio's file")
    return outcome


def _candidates(channel: str) -> list[int]:
    """Copies a run must look at: every one that may be listed, and every one with a listing not ended."""
    listable = Copy.objects.filter(status=Status.IN_STOCK, hold_order__isnull=True, price_cents__gt=0).values_list("id", flat=True)
    listed = Listing.objects.filter(channel=channel).exclude(status=ListingStatus.ENDED).values_list("copy_id", flat=True)
    return sorted(set(listable) | set(listed))


def _sync_listings(channel: str, counts: Counter, *, only_due: bool) -> None:
    errors = {}
    if only_due:
        errors = {listing.copy_id: listing for listing in Listing.objects.filter(channel=channel, status=ListingStatus.ERROR)}
    for copy_id in _candidates(channel):
        if copy_id in errors and not due(errors[copy_id]):
            counts["waiting"] += 1
            continue
        try:
            with copy_lock(copy_id, wait_seconds=10):
                counts[sync_listing(channel, copy_id)] += 1
        except TransientError:
            counts["busy"] += 1
        except Exception:   # one copy must not stop the run
            log.exception("sync of copy %s on %s failed", copy_id, channel)
            counts["failed"] += 1


def sync_all(channel: str) -> dict[str, int]:
    """Bring every listing on one channel in step (Biblio: then send the file)."""
    require_enabled(channel)
    with run_log(channel, SyncKind.LISTINGS) as counts:
        _sync_listings(channel, counts, only_due=False)
        if channel == "biblio":
            counts.update({f"file_{k}": v for k, v in upload_biblio().items()})
    return dict(counts)


def reconcile(channel: str) -> dict[str, int]:
    """Fix drift both ways: every copy that may be listed is (and at its price), every listing whose copy
    has gone is ended, failed ends are finished, and any listing the channel still shows live for a copy
    that may not be listed (even one this shop has no record of listing) is ended."""
    require_enabled(channel)
    handler = adapter(channel)
    with run_log(channel, SyncKind.RECONCILE) as counts:
        _sync_listings(channel, counts, only_due=True)
        for sku, external_id in handler.remote_live():
            copy = Copy.objects.filter(sku=sku).first()
            if copy is None:
                counts["unknown_sku"] += 1
                log.warning("%s shows %s live, which is not a copy in this shop; left alone", channel, sku)
                continue
            try:
                with copy_lock(copy.id, wait_seconds=10):
                    copy = _load(copy.id)
                    if unlistable(copy) is None:
                        continue
                    listing = _listing(copy, channel)
                    if listing.status == ListingStatus.ENDED or not listing.external_id:
                        _save(listing, status=ListingStatus.ACTIVE, external_id=external_id or listing.external_id,
                              detail=dict(listing.detail or {}, live=True))
                    counts["stray_" + sync_listing(channel, copy.id, copy)] += 1
            except TransientError:
                counts["busy"] += 1
            except Exception:
                log.exception("ending the stray %s listing of %s failed", channel, sku)
                counts["failed"] += 1
        if channel == "biblio" and biblio_needs_upload():
            counts.update({f"file_{k}": v for k, v in upload_biblio().items()})
    return dict(counts)


# -- Biblio's file ---------------------------------------------------------------------------------
def biblio_rows(*, purge: bool = False) -> tuple[list[feeds.Row], list[int], list[int]]:
    """The rows of Biblio's next file: every copy that may be listed, and (unless the file replaces the
    whole inventory) every Biblio listing to end. Returns the rows and the copy ids listed and ended."""
    rows, listed, ended = [], [], []
    for copy in Copy.objects.select_related("book").filter(status=Status.IN_STOCK, hold_order__isnull=True, price_cents__gt=0).order_by("id"):
        if unlistable(copy) is None:
            rows.append(feeds.Row(item_for(copy)))
            listed.append(copy.id)
    if not purge:
        for listing in Listing.objects.select_related("copy__book").filter(channel="biblio").exclude(status=ListingStatus.ENDED):
            if listing.copy_id not in listed and (listing.detail or {}).get("live"):
                rows.append(feeds.Row(item_for(listing.copy, price_cents=listing.price_cents or 100), quantity=0))
                ended.append(listing.copy_id)
    return rows, listed, ended


def biblio_needs_upload(now: datetime | None = None) -> bool:
    """Whether Biblio's file should go now: a listing waits for it, or a day has passed since the last one
    went (a daily full file puts right anything Biblio lost)."""
    if Listing.objects.filter(channel="biblio", status__in=(ListingStatus.PENDING, ListingStatus.ERROR)).exists():
        return True
    last = ChannelSync.objects.filter(channel="biblio", kind=SyncKind.FEED, error="", finished_at__isnull=False) \
        .order_by("-started_at").values_list("started_at", flat=True).first()
    return last is None or last < (now or timezone.now()) - timedelta(days=1)


def upload_biblio(*, purge: bool = False) -> dict[str, int]:
    """Send Biblio the file, then record what it now lists. A failed upload leaves every listing as it
    was, to go in the next file."""
    from .biblio import file_name, upload

    require_enabled("biblio")
    settings = current()
    with run_log("biblio", SyncKind.FEED) as counts:
        rows, listed, ended = biblio_rows(purge=purge)
        body = feeds.uiee(rows) if settings.biblio_format == "uiee" else feeds.tsv(rows)
        name = file_name(purge=purge)
        upload(body.encode("utf-8"), name)
        now = timezone.now()
        for copy in Copy.objects.select_related("book").filter(id__in=listed):
            listing = _listing(copy, "biblio")
            fingerprint = item_for(copy).fingerprint()
            _save(listing, status=ListingStatus.ACTIVE, external_id=copy.sku, price_cents=copy.price_cents, last_synced_at=now, error="",
                  attempts=0, detail=dict(listing.detail or {}, live=True, want=None, fingerprint=fingerprint, file=name))
        gone = Listing.objects.filter(channel="biblio").exclude(status=ListingStatus.ENDED).exclude(copy_id__in=listed)
        for listing in gone.select_related("copy"):
            if purge or listing.copy_id in ended or not (listing.detail or {}).get("live"):
                _save(listing, status=ListingStatus.ENDED, last_synced_at=now, error="", attempts=0,
                      detail=dict(listing.detail or {}, live=False, want=None, file=name))
        counts.update(listed=len(listed), ended=len(ended), rows=len(rows))
    return dict(counts)


# -- orders in -------------------------------------------------------------------------------------
def find_copy_sku(text: str | None) -> str | None:
    """The shop's SKU for a channel's: as given, or a UIEE record number mapped back."""
    for candidate in feeds.sku_from_feed(text or ""):
        if candidate and Copy.objects.filter(sku=candidate).exists():
            return candidate
    return None


def _payment_method(channel: str) -> str:
    return sales.CHANNEL_PAYMENT.get(channel, "other")


def import_order(co: ChannelOrder) -> tuple[Order, bool]:
    """A channel's order as an order here, once. Returns the order and whether it was made now.

    Lines are taken one SKU at a time; a copy that has gone (sold elsewhere, held by another order,
    withdrawn, or no such SKU) does not stop the rest. Such an order is flagged naming each SKU, and logged;
    an order of which nothing could be taken is flagged and cancelled here, for a person to cancel there."""
    found = Order.objects.filter(channel=co.channel, external_id=co.external_id).first()
    if found is not None:
        return found, False
    problems: list[str] = []
    taken: list[str] = []
    label = Channel(co.channel).label
    with transaction.atomic():
        try:
            order = sales.open_order(co.channel, fulfilment=Fulfilment.SHIP, email=co.email, name=co.name[:200], phone=co.phone[:40],
                                     note=co.note[:2000], external_id=co.external_id, channel_data=co.data,
                                     shipping_address=co.shipping_address)
        except IntegrityError:   # the same order, imported a moment ago by another worker
            return Order.objects.get(channel=co.channel, external_id=co.external_id), False
        for line in co.lines:
            sku = find_copy_sku(line.sku)
            if sku is None:
                problems.append(f"{line.sku or 'a line without a SKU'} ({line.title[:60] or 'no title'}) is not a copy in this shop")
                continue
            for unit in range(line.quantity):
                if unit > 0:
                    problems.append(f"{sku} was ordered {line.quantity} times; there is one copy")
                    break
                try:
                    sales.add_copy(order.id, sku, price_cents=line.price_cents)
                    taken.append(sku)
                except DomainError as exc:
                    # The reason a person reads says what happened; the error's own words go to the log.
                    problems.append(f"{sku} had already gone")
                    log.info("%s order %s: %s not taken: %s", co.channel, co.external_id, sku, exc,
                             extra={"channel": co.channel, "external_id": co.external_id, "sku": sku})
        locked = Order.objects.select_for_update().get(id=order.id)
        if not taken:
            sales.flag(locked, f"{label} order {co.external_id}: nothing on it could be taken: {'; '.join(problems)}. "
                               f"Cancel it on {label} and refund the buyer there.")
            sales.cancel(order.id, reason=f"nothing on {label} order {co.external_id} could be taken")
            log.error("%s order %s: nothing could be taken: %s", co.channel, co.external_id, "; ".join(problems),
                      extra={"channel": co.channel, "external_id": co.external_id})
            log_event("channel.order_refused", order_id=order.id, channel=co.channel, external_id=co.external_id, problems=problems)
            return Order.objects.get(id=order.id), True
        sales.set_amounts(locked, shipping_cents=co.shipping_cents, tax_cents=co.tax_cents, discount_cents=co.discount_cents)
        locked.refresh_from_db()
        if co.currency != locked.currency:
            problems.append(f"its amounts are in {co.currency}, not the shop's {locked.currency}")
        if co.paid_cents:
            due = sales.due_cents(locked)
            amount = min(co.paid_cents, due)
            if co.paid_cents != due and not problems:
                problems.append(f"{label} took {co.paid_cents / 100:.2f}, but the order here comes to {due / 100:.2f}")
            if amount > 0:
                sales.record_payment(order.id, _payment_method(co.channel), amount_cents=amount, reference=co.payment_reference or co.external_id,
                                     received_at=co.paid_at)
        sales.place(order.id, at=co.placed_at)
        for listing in Listing.objects.filter(channel=co.channel, copy__sku__in=taken).exclude(status=ListingStatus.ENDED):
            _save(listing, status=ListingStatus.ENDED, last_synced_at=timezone.now(), error="",
                  detail=dict(listing.detail or {}, live=False, want=None, ended=f"sold on {co.channel}"))
        if problems:
            reason = f"{label} order {co.external_id}: " + "; ".join(problems) + f". Cancel what could not be taken on {label}."
            sales.flag(Order.objects.select_for_update().get(id=order.id), reason)
            log.error("%s order %s needs a person: %s", co.channel, co.external_id, "; ".join(problems),
                      extra={"channel": co.channel, "external_id": co.external_id, "order_id": order.id})
        log_event("channel.order_imported", order_id=order.id, channel=co.channel, external_id=co.external_id, skus=taken,
                  problems=problems or None)
    return Order.objects.get(id=order.id), True


def cancel_from_channel(channel: str, external_id: str, reason: str = "") -> Order | None:
    """The channel cancelled an order: money still held here is refunded (its copies back on the shelf)
    and the order cancelled. One already handed over is flagged instead. Safe to repeat."""
    order = Order.objects.filter(channel=channel, external_id=external_id).first()
    if order is None or order.status == OrderStatus.CANCELLED:
        return order
    label = Channel(channel).label
    why = f"cancelled on {label}" + (f": {reason}" if reason else "")
    if order.status == OrderStatus.FULFILLED:
        if f"cancelled on {label}" not in order.attention_reason:
            with transaction.atomic():
                sales.flag(Order.objects.select_for_update().get(id=order.id), f"{why}, after it was fulfilled here; check what was sent")
        return Order.objects.get(id=order.id)
    with transaction.atomic():
        paid = sales.paid_cents(order)
        if paid > 0:
            if order.status != OrderStatus.PLACED:
                sales.flag(Order.objects.select_for_update().get(id=order.id), f"{why}, with money taken on an open order; refund it here")
                return Order.objects.get(id=order.id)
            lines = list(order.lines.filter(active=True, returned_at__isnull=True).values_list("id", flat=True))
            sales.refund(order.id, amount_cents=paid, method=_payment_method(channel), line_ids=lines, restock=True, reason=why,
                         reference=f"{external_id}:cancelled")
        sales.cancel(order.id, reason=why)
    return Order.objects.get(id=order.id)


def refund_from_channel(channel: str, external_id: str, refund_id: str, amount_cents: int, skus: list[str], restock: bool) -> Order | None:
    """The channel refunded money (and perhaps took lines back): the same refund here, once per refund id.
    Lines come back on the shelf, or are withdrawn when the channel did not restock them."""
    order = Order.objects.filter(channel=channel, external_id=external_id).first()
    if order is None or order.status not in (OrderStatus.PLACED, OrderStatus.FULFILLED):
        return order
    wanted = {s.lower() for s in skus}
    lines = [line.id for line in order.lines.filter(active=True, returned_at__isnull=True) if line.sku.lower() in wanted]
    amount = min(amount_cents, sales.paid_cents(order))
    label = Channel(channel).label
    with transaction.atomic():
        if amount <= 0:
            if lines:
                sales.flag(Order.objects.select_for_update().get(id=order.id),
                           f"{label} refund {refund_id} took back {', '.join(sorted(wanted))} without money; check and return them here")
            return Order.objects.get(id=order.id)
        sales.refund(order.id, amount_cents=amount, method=_payment_method(channel), line_ids=lines, restock=restock,
                     reason=f"refunded on {label}", reference=refund_id)
    return Order.objects.get(id=order.id)


def poll_orders(channel: str) -> dict[str, int]:
    """Bring in a channel's new orders (eBay, AbeBooks). Each order is imported on its own: one that fails
    is counted and logged, and the next poll tries it again."""
    require_enabled(channel)
    with run_log(channel, SyncKind.ORDERS) as counts:
        if channel == "ebay":
            from . import ebay

            last = ChannelSync.objects.filter(channel="ebay", kind=SyncKind.ORDERS, error="", finished_at__isnull=False) \
                .order_by("-started_at").values_list("started_at", flat=True).first()
            since = (last - timedelta(minutes=15)) if last else timezone.now() - timedelta(days=3)
            for raw in adapter("ebay").fetch_orders(since):
                counts["seen"] += 1
                try:
                    if ebay.is_cancelled(raw):
                        if cancel_from_channel("ebay", raw["orderId"], "the buyer or eBay cancelled it"):
                            counts["cancelled"] += 1
                        continue
                    co = ebay.parse_order(raw)
                    if co is None:
                        counts["unpaid"] += 1
                        continue
                    order, made = import_order(co)
                    counts["imported" if made else "known"] += 1
                    counts["flagged"] += int(made and order.needs_attention)
                except (DomainError, ProviderError, KeyError, ValueError) as exc:
                    counts["failed"] += 1
                    log.error("eBay order %s could not be imported: %s", raw.get("orderId"), exc)
        elif channel == "abebooks":
            from . import abebooks

            handler = adapter("abebooks")
            for po in handler.fetch_orders():
                counts["seen"] += 1
                try:
                    co = abebooks.parse_order(po)
                    order, made = import_order(co)
                    counts["imported" if made else "known"] += 1
                    counts["flagged"] += int(made and order.needs_attention)
                    # Still new on AbeBooks: accept it (a Seller Direct order whose earlier accept failed is tried again).
                    if order.status == OrderStatus.PLACED and handler.accept(co, set(order.lines.filter(active=True).values_list("sku", flat=True))):
                        counts["accepted"] += 1
                except (DomainError, ProviderError, KeyError, ValueError) as exc:
                    counts["failed"] += 1
                    log.error("AbeBooks order %s could not be imported: %s", po.get("id"), exc)
        else:
            raise ChannelsError(f"{channel} orders are not polled")
    return dict(counts)


def enter_biblio_order(*, order_id: str, lines: list[tuple[str, int | None]], shipping_cents: int = 0, tax_cents: int = 0,
                       paid_cents: int | None = None, email: str | None = None, name: str = "", phone: str = "",
                       address: dict[str, Any] | None = None, note: str = "") -> tuple[Order, bool]:
    """A Biblio order a person read from Biblio's email: its order number, the SKUs (each at its price, or
    the copy's), shipping and tax. Biblio takes the buyer's payment, so the order is paid what it comes to
    unless ``paid_cents`` says otherwise."""
    from .base import ChannelLine

    if not order_id.strip():
        raise ChannelsError("a Biblio order needs its order number")
    if not lines:
        raise ChannelsError("a Biblio order needs at least one SKU")
    channel_lines = []
    for sku, price in lines:
        copy = Copy.objects.filter(sku=find_copy_sku(sku) or sku).first()
        channel_lines.append(ChannelLine(sku=sku, price_cents=price if price is not None else (copy.price_cents if copy and copy.price_cents else 0)))
    subtotal = sum(line.price_cents for line in channel_lines)
    co = ChannelOrder(channel="biblio", external_id=order_id.strip(), lines=channel_lines, currency=current().currency,
                      shipping_cents=shipping_cents, tax_cents=tax_cents,
                      paid_cents=paid_cents if paid_cents is not None else subtotal + shipping_cents + tax_cents,
                      payment_reference=order_id.strip(), email=email, name=name, phone=phone, shipping_address=address,
                      note=note or f"Biblio order {order_id.strip()}", data={"order_id": order_id.strip(), "entered": True})
    return import_order(co)


# -- fulfilment out --------------------------------------------------------------------------------
PUSHED_CHANNELS = ("shopify", "ebay", "abebooks")


def push_fulfilment(shipment_id: int) -> str:
    """Tell the channel an order of theirs shipped, with its tracking, once per shipment. A refusal flags
    the order for a person; a transient failure raises for the task to retry."""
    shipment = Shipment.objects.select_related("order").filter(id=shipment_id).first()
    if shipment is None or shipment.order.channel not in PUSHED_CHANNELS:
        return "skipped"
    order = shipment.order
    if not current().channel_enabled(order.channel):
        log.warning("shipment %s of %s not sent: %s is off", shipment_id, order.number, order.channel)
        return "off"
    if ChannelSync.objects.filter(channel=order.channel, kind=SyncKind.FULFILMENT, counts__shipment_id=shipment_id, error="",
                                  finished_at__isnull=False).exists():
        return "sent already"
    label = Channel(order.channel).label
    try:
        with run_log(order.channel, SyncKind.FULFILMENT) as counts:
            counts.update(shipment_id=shipment_id, order_id=order.id)
            answer = adapter(order.channel).push_fulfilment(order, shipment)
            counts.update({k: v for k, v in answer.items() if isinstance(v, int)})
    except TransientError:
        raise
    except ProviderError as exc:
        log.warning("%s refused the fulfilment of order %s: %s", order.channel, order.number, exc,
                    extra={"channel": order.channel, "order_id": order.id})
        with transaction.atomic():
            sales.flag(Order.objects.select_for_update().get(id=order.id),
                       f"could not tell {label} it shipped: {label} refused it (the log has its answer); mark it shipped there")
        return "refused"
    log_event("channel.fulfilment_sent", order_id=order.id, channel=order.channel, carrier=shipment.carrier,
              tracking_number=shipment.tracking_number or None)
    return "sent"


# -- webhooks --------------------------------------------------------------------------------------
def record_webhook(provider: str, event_id: str, topic: str, payload: dict[str, Any]) -> tuple[WebhookEvent, bool]:
    """Keep a delivery once: a second delivery of the same id finds the first."""
    try:
        with transaction.atomic():
            return WebhookEvent.objects.get_or_create(provider=provider, event_id=event_id, defaults={"topic": topic, "payload": payload})
    except IntegrityError:
        return WebhookEvent.objects.get(provider=provider, event_id=event_id), False


def process_webhook(event_id: int) -> str:
    """Act on one stored delivery, once. Its error is kept for the reconcile run to try again."""
    from . import shopify

    with transaction.atomic():
        event = WebhookEvent.objects.select_for_update().filter(id=event_id).first()
        if event is None or event.processed_at is not None:
            return "done already"
        event.attempts += 1
        event.save(update_fields=["attempts"])
    outcome = "ignored"
    try:
        if event.provider == "shopify":
            payload = event.payload
            if event.topic == "orders/create":
                if payload.get("test"):
                    outcome = "ignored: a test order"
                else:
                    order, made = import_order(shopify.parse_order(payload))
                    outcome = f"{'imported' if made else 'known'} {order.number}"
            elif event.topic == "orders/cancelled":
                order = cancel_from_channel("shopify", str(payload["id"]), payload.get("cancel_reason") or "")
                outcome = f"cancelled {order.number}" if order else "unknown order"
            elif event.topic == "refunds/create":
                refund = shopify.parse_refund(payload)
                order = refund_from_channel("shopify", refund["order_id"], refund["refund_id"], refund["amount_cents"], refund["skus"],
                                            refund["restock"])
                outcome = f"refunded {order.number}" if order else "unknown order"
    except TransientError as exc:
        WebhookEvent.objects.filter(id=event.id).update(error=str(exc)[:2000])
        raise
    except Exception as exc:
        WebhookEvent.objects.filter(id=event.id).update(error=redact(str(exc))[:2000])
        log.exception("webhook %s %s (%s) failed", event.provider, event.topic, event.event_id)
        return "failed"
    WebhookEvent.objects.filter(id=event.id).update(processed_at=timezone.now(), error="")
    return outcome


def unprocessed_webhooks(max_attempts: int = 10) -> list[int]:
    """Deliveries that failed or were never picked up (older than two minutes), still worth trying."""
    cutoff = timezone.now() - timedelta(minutes=2)
    return list(WebhookEvent.objects.filter(processed_at__isnull=True, received_at__lt=cutoff, attempts__lt=max_attempts)
                .order_by("id").values_list("id", flat=True)[:500])


# -- reading ---------------------------------------------------------------------------------------
def listing_dict(listing: Listing) -> dict[str, Any]:
    return {"id": listing.id, "copy_id": listing.copy_id, "sku": listing.copy.sku, "title": listing.copy.book.title, "channel": listing.channel,
            "status": listing.status, "external_id": listing.external_id, "external_url": listing.external_url,
            "price_cents": listing.price_cents, "copy_status": listing.copy.status, "last_synced_at": iso(listing.last_synced_at),
            "error": listing.error or None, "attempts": listing.attempts, "want": (listing.detail or {}).get("want"),
            "updated_at": iso(listing.updated_at)}


def list_listings(*, channel: str | None = None, status: str | None = None, after_id: int = 0, limit: int = 50) -> list[dict[str, Any]]:
    query = Listing.objects.select_related("copy__book").filter(id__gt=after_id)
    if channel:
        query = query.filter(channel=check_channel(channel))
    if status:
        if status not in ListingStatus.values:
            raise ChannelsError(f"status must be one of: {', '.join(ListingStatus.values)}")
        query = query.filter(status=status)
    return [listing_dict(listing) for listing in query.order_by("id")[:limit]]


def get_listing(listing_id: int | str) -> Listing:
    text = str(listing_id)
    listing = Listing.objects.select_related("copy__book").filter(id=int(text)).first() if text.isdigit() else None
    if listing is None:
        raise ChannelsError(f"no listing {listing_id}")
    return listing


def _sync_dict(run: ChannelSync | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {"kind": run.kind, "started_at": iso(run.started_at), "finished_at": iso(run.finished_at), "counts": run.counts,
            "error": run.error or None}


def status() -> list[dict[str, Any]]:
    """Each channel: whether it is on (and what it still needs), its last runs, its listings by status, and
    its latest errors."""
    settings = current()
    by_status: dict[str, dict[str, int]] = {c: dict.fromkeys(ListingStatus.values, 0) for c in SALES_CHANNELS}
    for row in Listing.objects.values("channel", "status").annotate(n=Count("id")):
        by_status[row["channel"]][row["status"]] = row["n"]
    latest = {(r["channel"], r["kind"]): r["last"] for r in ChannelSync.objects.values("channel", "kind").annotate(last=Max("id"))}
    runs = {r.id: r for r in ChannelSync.objects.filter(id__in=latest.values())}
    out = []
    for channel in SALES_CHANNELS:
        errors = Listing.objects.select_related("copy").filter(channel=channel, status=ListingStatus.ERROR).order_by("-updated_at")[:10]
        last = {kind: _sync_dict(runs.get(latest.get((channel, kind)))) for kind in SyncKind.values if latest.get((channel, kind))}
        out.append({"channel": channel, "label": Channel(channel).label, "enabled": settings.channel_enabled(channel),
                    "paused": channel in settings.channels_paused, "missing": settings.channel_missing(channel), "last_sync": last,
                    "listings": by_status[channel],
                    "errors": [{"listing_id": e.id, "sku": e.copy.sku, "want": (e.detail or {}).get("want"), "error": e.error,
                                "at": iso(e.updated_at)} for e in errors],
                    "orders_needing_attention": Order.objects.filter(channel=channel, needs_attention=True).count()})
    return out


def feed(kind: str) -> str:
    """Every copy that may be listed, as a UIEE or tab-delimited file, for any marketplace that takes one."""
    rows = [feeds.Row(item_for(copy)) for copy in Copy.objects.select_related("book")
            .filter(status=Status.IN_STOCK, hold_order__isnull=True, price_cents__gt=0).order_by("id") if unlistable(copy) is None]
    if kind == "uiee":
        return feeds.uiee(rows)
    if kind == "tsv":
        return feeds.tsv(rows)
    raise ChannelsError("a feed is uiee or tsv")

