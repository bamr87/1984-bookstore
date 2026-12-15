"""What the shop has on each sales channel, the webhooks the channels sent, and a log of every sync run.

A ``Listing`` is one copy on one channel (unique together): its id there, its address, what it was listed
at, and where it stands. ``status`` is the last state the channel confirmed (``active``, ``ended``), or
``pending`` before the first answer, or ``error`` when the last attempt failed: ``detail["want"]`` then says
which way it was going (``listed`` or ``ended``), so the reconcile run knows what to finish.

A ``WebhookEvent`` is kept per provider and delivery id, so a delivery sent twice is processed once.
A ``ChannelSync`` row is one run (a listing sync, a reconcile, an order poll, a feed upload, a fulfilment
pushed): when it ran, what it counted, and the error that stopped it.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils import timezone


class ChannelName(models.TextChoices):
    SHOPIFY = "shopify", "Shopify"
    EBAY = "ebay", "eBay"
    ABEBOOKS = "abebooks", "AbeBooks"
    BIBLIO = "biblio", "Biblio"


class ListingStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    ACTIVE = "active", "Active"
    ENDED = "ended", "Ended"
    ERROR = "error", "Error"


class SyncKind(models.TextChoices):
    LISTINGS = "listings", "Listings sync"
    RECONCILE = "reconcile", "Reconcile"
    ORDERS = "orders", "Orders polled"
    FEED = "feed", "Feed uploaded"
    FULFILMENT = "fulfilment", "Fulfilment pushed"


class Listing(models.Model):
    copy = models.ForeignKey("inventory.Copy", on_delete=models.PROTECT, related_name="listings")
    channel = models.CharField(max_length=20, choices=ChannelName.choices)
    external_id = models.CharField(max_length=200, null=True, blank=True)   # Shopify's product gid, eBay's offer id, the SKU elsewhere
    external_url = models.TextField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=ListingStatus.choices, default=ListingStatus.PENDING)
    price_cents = models.IntegerField(null=True, blank=True)                # what it is listed at there
    last_synced_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    attempts = models.IntegerField(default=0)                               # failures in a row
    detail = models.JSONField(default=dict, blank=True)                     # the channel's other ids, the content's fingerprint, what it wants
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "channel_listings"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["copy", "channel"], name="channel_listings_copy_channel"),
            models.CheckConstraint(condition=Q(status__in=ListingStatus.values), name="channel_listings_status_valid"),
            models.CheckConstraint(condition=Q(channel__in=ChannelName.values), name="channel_listings_channel_valid"),
        ]
        indexes = [models.Index(fields=["channel", "status"], name="channel_listings_status")]

    def __str__(self) -> str:
        return f"{self.channel} {self.copy_id} ({self.status})"


class WebhookEvent(models.Model):
    provider = models.CharField(max_length=20)
    event_id = models.CharField(max_length=200)        # the provider's delivery id (X-Shopify-Webhook-Id, eBay's notificationId)
    topic = models.CharField(max_length=100)
    received_at = models.DateTimeField(default=timezone.now)
    processed_at = models.DateTimeField(null=True, blank=True)
    attempts = models.IntegerField(default=0)
    payload = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        db_table = "channel_webhook_events"
        ordering = ["-id"]
        constraints = [models.UniqueConstraint(fields=["provider", "event_id"], name="channel_webhook_events_unique")]
        indexes = [models.Index(fields=["received_at"], name="channel_webhooks_pending", condition=Q(processed_at__isnull=True))]

    def __str__(self) -> str:
        return f"{self.provider} {self.topic} {self.event_id}"


class ChannelSync(models.Model):
    channel = models.CharField(max_length=20, choices=ChannelName.choices)
    kind = models.CharField(max_length=20, choices=SyncKind.choices)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        db_table = "channel_syncs"
        ordering = ["-id"]
        indexes = [models.Index(fields=["channel", "kind", "-started_at"], name="channel_syncs_latest")]

    def __str__(self) -> str:
        return f"{self.channel} {self.kind} {self.started_at:%Y-%m-%d %H:%M}"
