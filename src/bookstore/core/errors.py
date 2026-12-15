"""One error envelope for every non-2xx API response (UPS-BE-20..22):
``{"error": {code, message, status, details, request_id, retry_after}}``.

Domain modules raise a ``DomainError`` subclass (``CatalogError``, ``InventoryError`` ...). A message that
starts with "no " is a missing thing (404 ``resource.not_found``); anything else broke a rule (409
``<domain>.conflict``), as the API has always answered.
"""

from __future__ import annotations

import logging
from typing import Any

from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from rest_framework import exceptions as drf
from rest_framework.views import exception_handler as drf_handler

from .logs import request_id_var

log = logging.getLogger("bookstore.api")


class DomainError(ValueError):
    """A rule of the shop was broken. Subclasses name the domain: ``CatalogError`` -> ``catalog.conflict``."""

    status: int | None = None
    code: str | None = None


class ApiError(Exception):
    """An error with an explicit status and code, raised by a view."""

    def __init__(self, status: int, code: str, message: str, details: list[Any] | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details, self.retry_after = status, code, message, details or [], retry_after


class Unavailable(Exception):
    """A service the request needs is switched off or down (Ollama, the graph, a sales channel): 503."""

    def __init__(self, message: str, code: str = "upstream.unavailable"):
        super().__init__(message)
        self.code = code


def envelope(status: int, code: str, message: str, details: list[Any] | None = None, retry_after: int | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "status": status, "details": details or [],
                      "request_id": request_id_var.get(), "retry_after": retry_after}}


def error_response(status: int, code: str, message: str, details: list[Any] | None = None, retry_after: int | None = None) -> JsonResponse:
    response = JsonResponse(envelope(status, code, message, details, retry_after), status=status)
    if retry_after is not None:
        response["Retry-After"] = str(retry_after)
    return response


def domain_status(exc: DomainError) -> tuple[int, str]:
    if exc.status and exc.code:
        return exc.status, exc.code
    message = str(exc)
    if message.startswith("no "):
        return 404, "resource.not_found"
    return 409, f"{type(exc).__name__.removesuffix('Error').lower()}.conflict"


def _field_details(detail: Any, prefix: str = "") -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if isinstance(detail, dict):
        for key, value in detail.items():
            out += _field_details(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(detail, list):
        for item in detail:
            if isinstance(item, (dict, list)):
                out += _field_details(item, prefix)
            else:
                out.append({"field": prefix or "body", "code": getattr(item, "code", "invalid"), "message": str(item)})
    else:
        out.append({"field": prefix or "body", "code": getattr(detail, "code", "invalid"), "message": str(detail)})
    return out


def exception_handler(exc: Exception, context: dict[str, Any]):
    """DRF's exception handler, answering in the envelope."""
    if isinstance(exc, DomainError):
        status, code = domain_status(exc)
        return error_response(status, code, str(exc))
    if isinstance(exc, ApiError):
        return error_response(exc.status, exc.code, exc.message, exc.details, exc.retry_after)
    if isinstance(exc, Unavailable):
        return error_response(503, exc.code, str(exc))
    if isinstance(exc, drf.ValidationError):
        return error_response(422, "request.invalid", "the request is not valid", _field_details(exc.detail))
    if isinstance(exc, drf.Throttled):
        return error_response(429, "rate.limited", "too many requests; try again later", retry_after=int(exc.wait or 1))
    if isinstance(exc, drf.NotAuthenticated):
        return error_response(401, "auth.required", "sign in, or send an API key")
    if isinstance(exc, drf.AuthenticationFailed):
        return error_response(401, "auth.invalid_token", str(exc.detail))
    if isinstance(exc, (drf.PermissionDenied, PermissionDenied)):
        return error_response(403, "auth.forbidden", "your account cannot do this")
    if isinstance(exc, (drf.NotFound, Http404)):
        return error_response(404, "resource.not_found", str(getattr(exc, "detail", "")) or "not found")
    if isinstance(exc, drf.MethodNotAllowed):
        return error_response(405, "request.method_not_allowed", str(exc.detail))
    if isinstance(exc, drf.ParseError):
        return error_response(400, "request.malformed", str(exc.detail))
    if isinstance(exc, drf.UnsupportedMediaType):
        return error_response(415, "request.unsupported_media_type", str(exc.detail))
    response = drf_handler(exc, context)
    if response is not None:
        return error_response(response.status_code, "request.error", str(getattr(exc, "detail", exc)))
    log.exception("unhandled error", exc_info=exc)
    return error_response(500, "internal.error", "something went wrong; the log has the details")
