from __future__ import annotations

from django.db import models
from django.utils import timezone


class LookupCache(models.Model):
    """A provider's answer by request, with when it was fetched: matching works offline from these."""

    key = models.TextField(primary_key=True)
    payload = models.JSONField()
    fetched_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "lookup_cache"

    def __str__(self) -> str:
        return self.key
