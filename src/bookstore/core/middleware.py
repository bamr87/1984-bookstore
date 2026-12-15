"""Every response carries ``X-Request-Id`` and ``X-App-Version`` (UPS-BE-04); every request logs one line
when it completes (UPS-OPS-11); the security headers Django lacks (UPS-OPS-23); and CORS from an explicit
allowlist (UPS-BE-06). An unhandled error under ``/api/`` answers in the envelope, never a trace."""

from __future__ import annotations

import logging
import re
import time
import uuid

from django.conf import settings
from django.http import HttpResponse

from .. import __version__
from .audit import current_actor
from .errors import error_response
from .logs import request_id_var

log = logging.getLogger("bookstore.request")
_VALID_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_QUIET = ("/healthz", "/readyz")


class RequestIdMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        inbound = request.headers.get("X-Request-Id", "")
        request_id = inbound if _VALID_ID.match(inbound) else uuid.uuid4().hex
        request.request_id = request_id
        token = request_id_var.set(request_id)
        actor_token = current_actor.set(None)
        started = time.perf_counter()
        try:
            response = self.get_response(request)
        finally:
            request_id_var.reset(token)
            current_actor.reset(actor_token)
        response["X-Request-Id"] = request_id
        response["X-App-Version"] = __version__
        if request.path not in _QUIET:
            log.info("%s %s %s", request.method, request.path, response.status_code, extra={
                "request_id": request_id, "method": request.method, "path": request.path, "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1)})
        return response

    def process_exception(self, request, exception):
        if request.path.startswith("/api/"):
            log.exception("unhandled error", extra={"request_id": getattr(request, "request_id", None), "path": request.path})
            return error_response(500, "internal.error", "something went wrong; the log has the details")
        return None


class SecurityHeadersMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=(), payment=(self \"https://js.stripe.com\")")
        if request.path.startswith("/api/") or request.path.startswith("/staff/") or request.path.startswith("/accounts/"):
            response.setdefault("Cache-Control", "no-store")
        return response


class CorsMiddleware:
    """Origins from ``BOOKSTORE_CORS_ORIGINS`` only; none by default. Credentials are never allowed."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        origin = request.headers.get("Origin")
        allowed = origin and origin in settings.SHOP.cors_origins and request.path.startswith("/api/")
        if allowed and request.method == "OPTIONS" and "Access-Control-Request-Method" in request.headers:
            response = HttpResponse(status=204)
            response["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE, OPTIONS"
            response["Access-Control-Allow-Headers"] = "Authorization, X-API-Key, Content-Type, X-Request-Id"
            response["Access-Control-Max-Age"] = "600"
        else:
            response = self.get_response(request)
        if allowed:
            response["Access-Control-Allow-Origin"] = origin
            response["Access-Control-Expose-Headers"] = "X-Request-Id, X-App-Version, Retry-After"
            response["Vary"] = "Origin"
        return response
