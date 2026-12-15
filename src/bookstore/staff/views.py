"""The staff workbench: one page (Search, Browse, Ask, Scan, Review, Stock, Insights) that runs on the
``/api/v1`` API with the signed-in person's session. Its script carries the request's CSP nonce, builds
every element from text, and sends the CSRF token (from the ``csrftoken`` cookie this view sets) with
every change."""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils.csp import CSP
from django.views.decorators.cache import never_cache
from django.views.decorators.csp import csp_override
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET

# Open Library's covers answer with a redirect to the Internet Archive, and Google Books' covers come from
# its own hosts: a cover is an image from one of them, and the page's policy must let the redirect land.
COVER_HOSTS = ("https://covers.openlibrary.org", "https://archive.org", "https://*.archive.org", "https://books.google.com",
               "https://*.googleusercontent.com")


def page_policy() -> dict[str, list[str]]:
    """The site's Content-Security-Policy, with the cover hosts' images allowed."""
    policy = {directive: list(values) for directive, values in settings.SECURE_CSP.items()}
    images = policy.setdefault("img-src", [CSP.SELF])
    policy["img-src"] = [*images, *(host for host in COVER_HOSTS if host not in images)]
    return policy


@require_GET
@never_cache
@csp_override(page_policy())
@login_required
@ensure_csrf_cookie
def index(request: HttpRequest) -> HttpResponse:
    """The workbench, for staff only: anyone else signed in is refused (403)."""
    if not (request.user.is_active and request.user.is_staff):
        raise PermissionDenied("the workbench is for the shop's staff")
    return render(request, "staff/index.html", {"person": request.user.name or request.user.email})
