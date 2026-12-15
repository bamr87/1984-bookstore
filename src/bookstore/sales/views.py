"""The till (``/staff/till/``) and its printable receipt. The page is a shell; till.js drives it through the
orders API with the signed-in clerk's session."""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie

from ..conf import current
from . import services
from .models import PaymentMethod


def _staff(request: HttpRequest) -> None:
    if not (request.user.is_active and request.user.is_staff):
        raise PermissionDenied


@login_required
@ensure_csrf_cookie
def till(request: HttpRequest) -> HttpResponse:
    _staff(request)
    methods = [(m, label) for m, label in PaymentMethod.choices if m in services.TILL_METHODS]
    return render(request, "sales/till.html", {
        "methods": methods, "can_refund": request.user.has_perm("sales.add_refund"),
        "tax_rate": current().pos_tax_basis_points / 100,
    })


@login_required
def receipt(request: HttpRequest, order_id: str) -> HttpResponse:
    _staff(request)
    return render(request, "sales/receipt.html", {"r": services.receipt(order_id)})
