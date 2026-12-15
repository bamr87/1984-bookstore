"""Public endpoints the channels call (outside ``/api``: no session, no API key, no CSRF token; each is
authenticated its own way).

``POST /webhooks/shopify``: orders/create, orders/cancelled and refunds/create. The body's HMAC-SHA256
(base64, with the app's client secret) must match ``X-Shopify-Hmac-Sha256`` (compared in constant time), or
the delivery is refused. A delivery is stored once by ``X-Shopify-Webhook-Id`` (Shopify sends the same id
when it retries), answered 200 at once (Shopify waits five seconds at most), and processed by a task.

``/webhooks/ebay/account-deletion``: eBay's marketplace account deletion notifications, which eBay requires
of every application with production keys. ``GET ?challenge_code=`` answers the SHA-256 of the code, the
verification token and this endpoint's registered address; ``POST`` acknowledges a notification. This shop
keeps no eBay user ids or user names (an eBay order keeps the shipping name and address, as a sales record
the law requires), so a deletion has nothing further to erase; it is recorded without the user's id.
"""

from __future__ import annotations

import hashlib
import json
import logging

from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from ..conf import current
from ..core.errors import error_response
from . import services, shopify
from .models import WebhookEvent

log = logging.getLogger("bookstore.channels")
SHOPIFY_TOPICS = {"orders/create", "orders/cancelled", "refunds/create"}


@csrf_exempt
@never_cache
@require_POST
def shopify_webhook(request: HttpRequest) -> HttpResponse:
    settings = current()
    secret = settings.shopify_webhook_secret
    if not secret:
        return error_response(503, "channels.not_configured", "Shopify webhooks are not configured")
    raw = request.body
    if not shopify.verify(raw, request.headers.get("X-Shopify-Hmac-Sha256"), secret):
        log.warning("a Shopify webhook with a bad signature was refused", extra={"topic": request.headers.get("X-Shopify-Topic")})
        return error_response(401, "auth.invalid_signature", "the signature does not match")
    shop = (request.headers.get("X-Shopify-Shop-Domain") or "").lower()
    if settings.shopify_store_domain and shop and shop != settings.shopify_store_domain:
        return error_response(401, "auth.invalid_signature", "this webhook is for another store")
    delivery, topic = request.headers.get("X-Shopify-Webhook-Id"), request.headers.get("X-Shopify-Topic", "")
    if not delivery or not topic:
        return error_response(400, "request.malformed", "X-Shopify-Webhook-Id and X-Shopify-Topic are required")
    try:
        payload = json.loads(raw)
    except ValueError:
        return error_response(400, "request.malformed", "the body is not JSON")
    if topic not in SHOPIFY_TOPICS:
        return JsonResponse({"ok": True, "ignored": topic})
    event, created = services.record_webhook("shopify", delivery[:200], topic, payload)
    if created or (event.processed_at is None and event.error):
        from .tasks import process_webhook

        event_id = event.id
        transaction.on_commit(lambda: _queue(process_webhook, event_id))
    return JsonResponse({"ok": True})


def _queue(task, event_id: int) -> None:
    try:
        task.delay(event_id)
    except Exception:   # stored: the reconcile run picks it up
        log.exception("could not queue webhook %s", event_id)


@csrf_exempt
@never_cache
@require_http_methods(["GET", "POST"])
def ebay_account_deletion(request: HttpRequest) -> HttpResponse:
    settings = current()
    token, endpoint = settings.ebay_verification_token, settings.ebay_notification_endpoint
    if not token or not endpoint:
        return error_response(503, "channels.not_configured", "eBay account deletion notifications are not configured")
    if request.method == "GET":
        code = request.GET.get("challenge_code", "")
        if not code or len(code) > 200:
            return error_response(400, "request.malformed", "challenge_code is required")
        digest = hashlib.sha256((code + token + endpoint).encode("utf-8")).hexdigest()
        return JsonResponse({"challengeResponse": digest})
    try:
        body = json.loads(request.body)
        notification = body["notification"]
        topic = body.get("metadata", {}).get("topic", "")
        notification_id = str(notification["notificationId"])
    except (ValueError, KeyError, TypeError):
        return error_response(400, "request.malformed", "not an eBay notification")
    user = str((notification.get("data") or {}).get("userId") or "")
    services.record_webhook("ebay", notification_id[:200], topic[:100] or "MARKETPLACE_ACCOUNT_DELETION", {
        "eventDate": notification.get("eventDate"), "user": hashlib.sha256(user.encode()).hexdigest()[:16] if user else None,
        "kept": "nothing: the shop keeps no eBay user ids or user names"})
    WebhookEvent.objects.filter(provider="ebay", event_id=notification_id[:200], processed_at__isnull=True).update(processed_at=timezone.now())
    return HttpResponse(status=204)
