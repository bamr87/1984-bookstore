"""Stock: physical copies of catalogued books and the shelves they sit on.

A copy has a SKU (``<book id>-<n>``, printable on a shelf label), a condition, a status and a location.
Its status moves ``in_stock -> reserved -> sold`` (or ``withdrawn``). A copy is unique: a used book sold on
one channel is gone from every other, so every status change takes the copy's row lock
(``select_for_update``) and goes through ``inventory.services``.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class Condition(models.TextChoices):
    NEW = "new", "New"
    FINE = "fine", "Fine"
    VERY_GOOD = "very_good", "Very good"
    GOOD = "good", "Good"
    FAIR = "fair", "Fair"
    POOR = "poor", "Poor"


class Status(models.TextChoices):
    IN_STOCK = "in_stock", "In stock"
    RESERVED = "reserved", "Reserved"
    SOLD = "sold", "Sold"
    WITHDRAWN = "withdrawn", "Withdrawn"


class Location(models.Model):
    """A shelf by path (``Fiction/British/A-F``), with its parents made as needed."""

    path = models.TextField()
    name = models.TextField()
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "locations"
        constraints = [models.UniqueConstraint(Lower("path"), name="locations_path_ci")]
        ordering = ["path"]

    def __str__(self) -> str:
        return self.path


class Copy(models.Model):
    book = models.ForeignKey("catalog.Book", on_delete=models.PROTECT, related_name="copies")
    sku = models.CharField(max_length=40, unique=True)
    condition = models.CharField(max_length=20, choices=Condition.choices, default=Condition.GOOD)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IN_STOCK, db_index=True)
    location = models.ForeignKey(Location, null=True, blank=True, on_delete=models.SET_NULL, related_name="copies")
    cost_cents = models.IntegerField(null=True, blank=True)
    price_cents = models.IntegerField(null=True, blank=True)
    acquired_at = models.DateTimeField(default=timezone.now)
    sold_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(null=True, blank=True)                 # the shop's own notes; never shown to a buyer
    # What a buyer and the marketplaces see about this copy.
    condition_notes = models.TextField(null=True, blank=True)       # "Jacket price-clipped; light foxing to the endpapers"
    jacket_condition = models.CharField(max_length=20, choices=Condition.choices, null=True, blank=True)
    first_edition = models.BooleanField(default=False)
    signed = models.BooleanField(default=False)
    weight_grams = models.IntegerField(null=True, blank=True)       # for shipping quotes
    # A hold for an order being made (a till ticket, a checkout): the copy is reserved until then.
    hold_order = models.ForeignKey("sales.Order", null=True, blank=True, on_delete=models.SET_NULL, related_name="held_copies")
    held_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "copies"
        verbose_name_plural = "copies"
        constraints = [
            models.CheckConstraint(condition=Q(price_cents__isnull=True) | Q(price_cents__gte=0), name="copies_price_nonnegative"),
            models.CheckConstraint(condition=Q(cost_cents__isnull=True) | Q(cost_cents__gte=0), name="copies_cost_nonnegative"),
            models.CheckConstraint(condition=Q(status__in=Status.values), name="copies_status_valid"),
            models.CheckConstraint(condition=Q(condition__in=Condition.values), name="copies_condition_valid"),
        ]
        indexes = [models.Index(fields=["book", "status"], name="copies_book_status"),
                   models.Index(fields=["held_until"], name="copies_held_until", condition=Q(held_until__isnull=False))]

    def __str__(self) -> str:
        return self.sku
