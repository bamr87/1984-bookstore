"""The open market: what copies are offered for, by ISBN (or, for a book with none, by title) and source,
kept as history; which ISBNs price which book; each book's estimated retail value; and its signs of rarity."""

from __future__ import annotations

from django.db import models
from django.db.models import F, Q
from django.utils import timezone


class MarketQuote(models.Model):
    source = models.CharField(max_length=40)
    isbn13 = models.CharField(max_length=13, null=True, blank=True)
    book = models.ForeignKey("catalog.Book", null=True, blank=True, on_delete=models.CASCADE, related_name="market_quotes")
    query = models.TextField(null=True, blank=True)
    found = models.BooleanField(default=False)
    used_cents = models.IntegerField(null=True, blank=True)
    used_offers = models.IntegerField(null=True, blank=True)
    new_cents = models.IntegerField(null=True, blank=True)
    new_offers = models.IntegerField(null=True, blank=True)
    market_cents = models.IntegerField(null=True, blank=True)
    low_cents = models.IntegerField(null=True, blank=True)
    median_cents = models.IntegerField(null=True, blank=True)
    high_cents = models.IntegerField(null=True, blank=True)
    listings = models.IntegerField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="USD")
    url = models.TextField(null=True, blank=True)
    raw = models.JSONField(default=dict)
    fetched_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "market_quotes"
        constraints = [models.CheckConstraint(condition=Q(isbn13__isnull=False) | Q(book__isnull=False), name="market_quotes_isbn_or_book")]
        indexes = [models.Index(fields=["isbn13", "source", "fetched_at"], name="market_quotes_isbn"),
                   models.Index(fields=["book", "source", "fetched_at"], name="market_quotes_book")]

    def __str__(self) -> str:
        return f"{self.source} {self.isbn13 or self.book_id}"


class MarketIsbn(models.Model):
    book = models.ForeignKey("catalog.Book", on_delete=models.CASCADE, related_name="market_isbns")
    isbn13 = models.CharField(max_length=13, db_index=True)
    relation = models.CharField(max_length=40)

    class Meta:
        db_table = "market_isbns"
        constraints = [models.UniqueConstraint(fields=["book", "isbn13"], name="market_isbns_unique")]

    def __str__(self) -> str:
        return f"{self.book_id}: {self.isbn13}"


class Basis(models.TextChoices):
    EDITION = "edition", "Its edition"
    WORK = "work", "Other editions of the work"
    TITLE = "title", "A title search"
    SIMILAR = "similar", "Similar books"


class Confidence(models.TextChoices):
    HIGH = "high", "High"
    MEDIUM = "medium", "Medium"
    LOW = "low", "Low"


class BookValue(models.Model):
    """A book's estimated retail value for a used copy, with its basis, confidence and explanation; the shop's
    base price beside it; and the two added up by the database, so a sum or a sort never disagrees with its parts."""

    book = models.OneToOneField("catalog.Book", primary_key=True, on_delete=models.CASCADE, related_name="value")
    value_cents = models.IntegerField()
    low_cents = models.IntegerField(null=True, blank=True)
    high_cents = models.IntegerField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="USD")
    basis = models.CharField(max_length=10, choices=Basis.choices)
    confidence = models.CharField(max_length=10, choices=Confidence.choices)
    points = models.IntegerField(default=0)
    offers = models.IntegerField(default=0)
    explanation = models.TextField()
    detail = models.JSONField(default=dict)
    base_cents = models.IntegerField(default=0)
    total_cents = models.GeneratedField(expression=F("value_cents") + F("base_cents"), output_field=models.IntegerField(), db_persist=True)
    computed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "book_values"
        indexes = [models.Index(fields=["total_cents"], name="book_values_total")]

    def __str__(self) -> str:
        return f"{self.book_id}: {self.value_cents}"


class RarityLevel(models.TextChoices):
    RARE = "rare", "Rare"
    SCARCE = "scarce", "Scarce"


class BookRarity(models.Model):
    book = models.OneToOneField("catalog.Book", primary_key=True, on_delete=models.CASCADE, related_name="rarity")
    score = models.IntegerField()
    level = models.CharField(max_length=10, choices=RarityLevel.choices, null=True, blank=True)
    signals = models.JSONField(default=list)
    asking_cents = models.IntegerField(null=True, blank=True)
    computed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "book_rarity"

    def __str__(self) -> str:
        return f"{self.book_id}: {self.level or self.score}"
