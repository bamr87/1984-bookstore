"""API keys in ``Authorization: Bearer bk_…`` or ``X-API-Key: bk_…`` (UPS-BE-50), never in a query string."""

from __future__ import annotations

import hmac

from django.utils import timezone
from rest_framework import authentication, exceptions

from .models import ApiKey


def parse(raw: str) -> tuple[str, str] | None:
    parts = raw.strip().split("_", 2)
    if len(parts) != 3 or parts[0] != "bk" or len(parts[1]) != 8 or not parts[2]:
        return None
    return parts[1], parts[2]


class ApiKeyAuthentication(authentication.BaseAuthentication):
    keyword = "Bearer"

    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        raw = header[len(self.keyword) + 1:] if header.startswith(f"{self.keyword} bk_") else request.headers.get("X-API-Key", "")
        if not raw:
            return None
        parsed = parse(raw)
        if parsed is None:
            raise exceptions.AuthenticationFailed("that is not an API key this shop issued")
        prefix, secret = parsed
        key = ApiKey.objects.select_related("user").filter(prefix=prefix, revoked_at__isnull=True).first()
        if key is None or not hmac.compare_digest(key.digest, ApiKey.hash(secret)) or not key.user.is_active:
            raise exceptions.AuthenticationFailed("the API key is wrong or revoked")
        if key.last_used_at is None or (timezone.now() - key.last_used_at).total_seconds() > 300:
            ApiKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
        return key.user, key

    def authenticate_header(self, request):
        return self.keyword
