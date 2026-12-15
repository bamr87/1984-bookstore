"""The staff workbench: one page (Search, Browse, Ask, Scan, Review, Stock, Insights) that runs on the
``/api/v1`` API with the signed-in person's session. Its script carries the request's CSP nonce, builds
every element from text, and sends the CSRF token (from the ``csrftoken`` cookie this view sets) with
every change."""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET


@require_GET
@never_cache
@login_required
@ensure_csrf_cookie
def index(request: HttpRequest) -> HttpResponse:
    """The workbench, for staff only: anyone else signed in is refused (403)."""
    if not (request.user.is_active and request.user.is_staff):
        raise PermissionDenied("the workbench is for the shop's staff")
    return render(request, "staff/index.html", {"person": request.user.name or request.user.email})
