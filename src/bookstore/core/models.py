"""The audit trail: every change to the catalog, stock or an order records one event (``audit.log_event``)."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class AuditEvent(models.Model):
    """One change, with what it touched and a JSON detail. Book, copy and order ids are plain numbers, not
    foreign keys, so the trail outlives what it describes (a deleted book keeps its history)."""

    at = models.DateTimeField(default=timezone.now, db_index=True)
    kind = models.CharField(max_length=60, db_index=True)
    book_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    copy_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    order_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    detail = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = "events"
        ordering = ["-id"]

    def __str__(self) -> str:
        return f"{self.at:%Y-%m-%d %H:%M} {self.kind}"
