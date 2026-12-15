"""The web store's own records: the shipping rates the shop charges, the Stripe events already handled,
what the public Ask has spent this month, and the want list.

Orders, payments and refunds are ``sales`` models: the web store is the channel ``web`` and goes through
``sales.services`` like every other channel.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class ShippingRate(models.Model):
    """A way of sending books, offered at checkout. It costs ``base_cents`` plus ``per_item_cents`` for every
    book in the order (Media Mail: 4.00 plus 1.00 a book)."""

    name = models.CharField(max_length=100, help_text="What the buyer sees, e.g. 'Media Mail'")
    base_cents = models.PositiveIntegerField(help_text="Cents per order")
    per_item_cents = models.PositiveIntegerField(default=0, help_text="Cents for each book in the order")
    min_days = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Business days, at the soonest")
    max_days = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Business days, at the latest")
    countries = models.CharField(max_length=200, blank=True,
                                 help_text="Two-letter country codes it ships to, comma-separated; empty: every country the shop ships to")
    active = models.BooleanField(default=True)
    position = models.PositiveSmallIntegerField(default=0, help_text="Lower comes first at checkout")

    class Meta:
        db_table = "shipping_rates"
        ordering = ["position", "base_cents", "id"]
        constraints = [models.CheckConstraint(condition=Q(min_days__isnull=True) | Q(max_days__isnull=True) | Q(min_days__lte=models.F("max_days")),
                                              name="shipping_rates_days_ordered")]

    def __str__(self) -> str:
        return self.name

    def country_codes(self) -> tuple[str, ...]:
        return tuple(c.strip().upper() for c in self.countries.split(",") if c.strip())

    def serves(self, country: str) -> bool:
        codes = self.country_codes()
        return not codes or country.upper() in codes

    def amount_for(self, books: int) -> int:
        return self.base_cents + self.per_item_cents * max(books, 0)


class StripeEvent(models.Model):
    """A Stripe webhook event, kept once it is handled: a second delivery of the same event changes nothing.
    It also holds what the event said about money (the payment or refund id and the amount), so a payment
    that could not be applied to its order (cancelled, or a copy gone) is never lost."""

    event_id = models.CharField(max_length=255, unique=True)
    type = models.CharField(max_length=100)
    order = models.ForeignKey("sales.Order", null=True, blank=True, on_delete=models.SET_NULL, related_name="stripe_events")
    reference = models.CharField(max_length=255, blank=True)     # the payment intent, refund or session id it concerns
    amount_cents = models.IntegerField(null=True, blank=True)
    outcome = models.CharField(max_length=40, blank=True)        # placed, cancelled, refunded, flagged, ignored ...
    note = models.TextField(blank=True)
    received_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "stripe_events"
        ordering = ["-id"]

    def __str__(self) -> str:
        return f"{self.type} {self.event_id}"


class AskUsage(models.Model):
    """What the public Ask has used in a month. ``cost_microcents`` adds each answer's tokens at the prices
    of the day (a millionth of a cent, so nothing is lost to rounding); ``cost_cents`` is it rounded up."""

    month = models.DateField(unique=True)   # the first day of the month
    requests = models.PositiveIntegerField(default=0)
    tokens_in = models.BigIntegerField(default=0)
    tokens_out = models.BigIntegerField(default=0)
    cost_microcents = models.BigIntegerField(default=0)
    cost_cents = models.IntegerField(default=0)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ask_usage"
        ordering = ["-month"]
        verbose_name_plural = "Ask usage"

    def __str__(self) -> str:
        return f"{self.month:%Y-%m}: {self.requests} questions"


class WantedBook(models.Model):
    """Someone who wants a book the shop has none of. A guest confirms their address by an emailed link
    first (double opt-in); a signed-in customer with a verified address is confirmed at once. When a copy
    comes into stock, each confirmed entry is emailed once."""

    book = models.ForeignKey("catalog.Book", on_delete=models.CASCADE, related_name="wanted_by")
    email = models.EmailField()
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="wanted_books")
    token = models.CharField(max_length=64, unique=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    notified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "wanted_books"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint("book", Lower("email"), name="wanted_books_book_email")]
        indexes = [models.Index(fields=["book"], name="wanted_books_waiting",
                                condition=Q(confirmed_at__isnull=False, notified_at__isnull=True))]

    def __str__(self) -> str:
        return f"{self.book_id}: {self.email}"
