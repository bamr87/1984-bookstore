"""Rate limits for the public pages that cost something to answer (Ask, search inside the books, the want
list's emails), counted per client in the cache (Redis in production, so every worker shares them).

A client is its address: ``REMOTE_ADDR``, or behind the shop's reverse proxy (``BOOKSTORE_BEHIND_PROXY``)
the right-most ``X-Forwarded-For`` entry, the one the proxy itself added. Entries further left are what the
client sent and could be anything, so they are never trusted. Addresses are hashed before they become keys.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

from django.core.cache import cache
from django.http import HttpRequest

from ..conf import current


@dataclass(frozen=True)
class Limit:
    count: int
    seconds: int


def client_ip(request: HttpRequest) -> str:
    if current().behind_proxy:
        forwarded = [part.strip() for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if part.strip()]
        if forwarded:
            return forwarded[-1]
    return request.META.get("REMOTE_ADDR") or "unknown"


def _key(scope: str, who: str, limit: Limit, window: int) -> str:
    digest = hashlib.sha256(who.encode()).hexdigest()[:24]
    return f"rl:{scope}:{limit.seconds}:{window}:{digest}"


def check(scope: str, request: HttpRequest, limits: list[Limit], *, spend: bool = True) -> int | None:
    """Count one request against each of ``limits`` (fixed windows). Returns the seconds to wait when one
    is exceeded, else None. ``spend=False`` only looks, without counting."""
    who = client_ip(request)
    now = time.time()
    wait = None
    for limit in limits:
        if limit.count <= 0:
            return limit.seconds
        window = int(now // limit.seconds)
        key = _key(scope, who, limit, window)
        if spend:
            cache.add(key, 0, timeout=limit.seconds + 5)
            try:
                used = cache.incr(key)
            except ValueError:   # evicted between add and incr: start again
                cache.set(key, 1, timeout=limit.seconds + 5)
                used = 1
        else:
            used = (cache.get(key) or 0) + 1
        if used > limit.count:
            left = int(limit.seconds - now % limit.seconds) + 1
            wait = max(wait or 0, left)
    return wait
