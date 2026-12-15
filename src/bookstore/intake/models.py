"""Intake: every scan is a record (what it saw, its candidates, how it was resolved), so each catalog entry
traces back to its source and a bad match can be examined again."""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils import timezone


class ScanStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    REVIEW = "review", "Review"
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"


class Scan(models.Model):
    source = models.CharField(max_length=40)
    source_ref = models.TextField(null=True, blank=True)           # unique per source: a card number, a file and row
    raw = models.JSONField(null=True, blank=True)                  # what the source gave, verbatim
    parsed = models.JSONField()                                    # the Observation read from it
    status = models.CharField(max_length=20, choices=ScanStatus.choices, default=ScanStatus.PENDING, db_index=True)
    resolution = models.CharField(max_length=40, null=True, blank=True)   # auto | manual | as_scanned | verdict ...
    candidates = models.JSONField(null=True, blank=True)
    confidence = models.FloatField(null=True, blank=True)
    note = models.TextField(null=True, blank=True)
    book = models.ForeignKey("catalog.Book", null=True, blank=True, on_delete=models.SET_NULL, related_name="scans")
    image = models.FileField(upload_to="scans/%Y/%m/", null=True, blank=True)   # an uploaded photo the scan was read from
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "scans"
        constraints = [models.UniqueConstraint(fields=["source", "source_ref"], condition=Q(source_ref__isnull=False), name="scans_source_ref_unique")]
        indexes = [models.Index(fields=["book", "source"], name="scans_book")]

    def __str__(self) -> str:
        return f"scan {self.pk} ({self.source})"


class Confidence(models.TextChoices):
    HIGH = "high", "High"
    MEDIUM = "medium", "Medium"
    LOW = "low", "Low"


class Decision(models.TextChoices):
    ACCEPTED = "accepted", "Accepted"
    SUGGESTED = "suggested", "Suggested"
    NONE = "none", "None"
    FAILED = "failed", "Failed"


class ScanRematch(models.Model):
    """A language model's reading of a card waiting in review, and its verdict on the candidates."""

    scan = models.ForeignKey(Scan, on_delete=models.CASCADE, related_name="rematches")
    model = models.CharField(max_length=100)
    reading = models.JSONField(default=dict)
    choice = models.TextField(null=True, blank=True)
    confidence = models.CharField(max_length=10, choices=Confidence.choices, null=True, blank=True)
    reason = models.TextField(null=True, blank=True)
    decision = models.CharField(max_length=20, choices=Decision.choices)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "scan_rematches"
        indexes = [models.Index(fields=["scan", "at"], name="scan_rematches_scan")]

    def __str__(self) -> str:
        return f"scan {self.scan_id}: {self.decision}"
