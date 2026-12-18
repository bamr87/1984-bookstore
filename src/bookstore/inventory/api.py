"""``/api/v1``: receiving copies, the copies themselves and their moves, locations and the shelving plan."""

from __future__ import annotations

from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.request import Request
from rest_framework.response import Response

from ..accounts.permissions import HasPerm
from ..catalog.api import find_book, valid
from ..catalog.organize import apply_plan, shelving_plan
from ..core.api import acting, cursor, flag, limit, money, out, page
from . import services
from .models import Condition


class ReceiveIn(serializers.Serializer):
    quantity = serializers.IntegerField(min_value=1, max_value=500, default=1)
    condition = serializers.CharField(max_length=20, default="good")
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    cost = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    location = serializers.CharField(max_length=300, required=False, allow_null=True, allow_blank=True)
    notes = serializers.CharField(max_length=2000, required=False, allow_null=True, allow_blank=True)
    condition_notes = serializers.CharField(max_length=2000, required=False, allow_null=True, allow_blank=True)
    jacket_condition = serializers.ChoiceField(choices=Condition.values, required=False, allow_null=True)
    first_edition = serializers.BooleanField(required=False)
    signed = serializers.BooleanField(required=False)
    weight_grams = serializers.IntegerField(min_value=1, max_value=50000, required=False, allow_null=True)


class CopyPatch(serializers.Serializer):
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    condition = serializers.CharField(max_length=20, required=False)
    location = serializers.CharField(max_length=300, required=False, allow_null=True, allow_blank=True)
    notes = serializers.CharField(max_length=2000, required=False, allow_null=True, allow_blank=True)
    condition_notes = serializers.CharField(max_length=2000, required=False, allow_null=True, allow_blank=True)
    jacket_condition = serializers.ChoiceField(choices=Condition.values, required=False, allow_null=True)
    first_edition = serializers.BooleanField(required=False)
    signed = serializers.BooleanField(required=False)
    weight_grams = serializers.IntegerField(min_value=1, max_value=50000, required=False, allow_null=True)


class SellIn(serializers.Serializer):
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    channel = serializers.ChoiceField(choices=["store", "web", "shopify", "ebay", "abebooks", "biblio", "other"], default="store")


class NoteIn(serializers.Serializer):
    note = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)


class ReturnIn(serializers.Serializer):
    restock = serializers.BooleanField(default=True, help_text="Back on the shelf (false: withdrawn, e.g. damaged)")
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class WithdrawIn(serializers.Serializer):
    reason = serializers.CharField(max_length=500)


DESCRIBE = ("notes", "condition_notes", "jacket_condition", "first_edition", "signed", "weight_grams")


@extend_schema(tags=["inventory"], request=ReceiveIn)
@api_view(["POST"])
def receive(request: Request, book_id: str) -> Response:
    body = valid(ReceiveIn, request)
    acting(request)
    copies = services.receive(
        find_book(book_id)["id"], quantity=body["quantity"], condition=body["condition"], price_cents=money(body.get("price"), "price"),
        cost_cents=money(body.get("cost"), "cost"), location=body.get("location") or None, notes=body.get("notes") or None,
        **{k: body[k] for k in DESCRIBE[1:] if body.get(k) not in (None, "")},
    )
    return Response({"items": out(copies)}, status=201)


@extend_schema(tags=["inventory"])
@api_view(["GET"])
def copies(request: Request) -> Response:
    n = limit(request, 100, 500)
    book_id = request.query_params.get("book_id")
    items = services.list_copies(book_id=int(book_id) if book_id and book_id.isdigit() else None, status=request.query_params.get("status"),
                                 location=request.query_params.get("location"), after_id=cursor(request.query_params.get("cursor")), limit=n)
    return Response(page(items, n))


@extend_schema(tags=["inventory"], request=CopyPatch)
@api_view(["GET", "PATCH"])
def copy(request: Request, ref: str) -> Response:
    if request.method == "GET":
        return Response(out(services.get_copy(ref)))
    fields = valid(CopyPatch, request, partial=True)
    acting(request)
    current = services.get_copy(ref)
    if "price" in fields:
        current = services.set_price(current["id"], money(fields["price"], "price"))
    if fields.get("condition"):
        current = services.set_condition(current["id"], fields["condition"])
    if "location" in fields:
        current = services.move(current["id"], fields["location"] or None)
    described = {k: fields[k] for k in DESCRIBE if k in fields}
    if described:
        current = services.describe(current["id"], **described)
    return Response(out(current))


@extend_schema(tags=["inventory"], request=SellIn)
@api_view(["POST"])
@permission_classes([HasPerm.of("sales.add_order")])
def sell(request: Request, ref: str) -> Response:
    body = valid(SellIn, request)
    acting(request)
    return Response(out(services.sell(ref, price_cents=money(body.get("price"), "price"), channel=body["channel"])))


@extend_schema(tags=["inventory"], request=ReturnIn)
@api_view(["POST"])
@permission_classes([HasPerm.of("sales.add_refund")])
def return_copy(request: Request, ref: str) -> Response:
    """A sold copy comes back and its price is refunded the way it was paid (managers and the owner)."""
    body = valid(ReturnIn, request)
    acting(request)
    return Response(out(services.return_sale(ref, restock=body["restock"], reason=body["reason"])))


@extend_schema(tags=["inventory"], request=NoteIn)
@api_view(["POST"])
def reserve(request: Request, ref: str) -> Response:
    acting(request)
    return Response(out(services.reserve(ref, valid(NoteIn, request).get("note"))))


@extend_schema(tags=["inventory"], request=None)
@api_view(["POST"])
def release(request: Request, ref: str) -> Response:
    acting(request)
    return Response(out(services.release(ref)))


@extend_schema(tags=["inventory"], request=WithdrawIn)
@api_view(["POST"])
def withdraw(request: Request, ref: str) -> Response:
    acting(request)
    return Response(out(services.withdraw(ref, valid(WithdrawIn, request)["reason"])))


@extend_schema(tags=["organize"])
@api_view(["GET"])
def locations(request: Request) -> Response:
    return Response({"items": out(services.locations())})


@extend_schema(tags=["organize"])
@api_view(["GET"])
def plan(request: Request) -> Response:
    root = request.query_params.get("root", "")
    return Response({"items": out(shelving_plan(root=root, only_unshelved=not flag(request, "all_copies")))})


@extend_schema(tags=["organize"], request=None)
@api_view(["POST"])
def apply(request: Request) -> Response:
    acting(request)
    steps = shelving_plan(root=request.query_params.get("root", ""), only_unshelved=not flag(request, "all_copies"))
    return Response({"moved": apply_plan(steps)})


urlpatterns = [
    path("books/<str:book_id>/copies", receive, name="receive"),
    path("copies", copies, name="copies"),
    path("copies/<str:ref>", copy, name="copy"),
    path("copies/<str:ref>/sell", sell, name="copy-sell"),
    path("copies/<str:ref>/return", return_copy, name="copy-return"),
    path("copies/<str:ref>/reserve", reserve, name="copy-reserve"),
    path("copies/<str:ref>/release", release, name="copy-release"),
    path("copies/<str:ref>/withdraw", withdraw, name="copy-withdraw"),
    path("locations", locations, name="locations"),
    path("shelving-plan", plan, name="shelving-plan"),
    path("shelving-plan/apply", apply, name="shelving-plan-apply"),
]
