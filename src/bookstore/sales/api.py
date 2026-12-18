"""``/api/v1``: orders from every channel, and the till's steps (open a ticket, scan, discount, take money,
complete; cancel; refund). Clerks sell; refunds need a manager or the owner (``sales.add_refund``)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.request import Request
from rest_framework.response import Response

from ..accounts.permissions import HasPerm, IsStaff
from ..catalog.api import valid
from ..core.api import acting, cursor, flag, limit, money, out
from ..core.errors import ApiError
from . import services
from .models import Channel, Fulfilment, PaymentMethod

SELL = HasPerm.of("sales.add_order")
CHANGE = HasPerm.of("sales.change_order")
REFUND = HasPerm.of("sales.add_refund")


class OpenIn(serializers.Serializer):
    channel = serializers.ChoiceField(choices=Channel.values, default=Channel.STORE)
    fulfilment = serializers.ChoiceField(choices=Fulfilment.values, required=False, allow_null=True)
    email = serializers.EmailField(required=False, allow_null=True, allow_blank=True)
    name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    phone = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


class LineIn(serializers.Serializer):
    ref = serializers.CharField(max_length=40, help_text="A SKU or a copy id")
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True,
                                  help_text="A price other than the ticket's, e.g. '4.00'")


class DiscountIn(serializers.Serializer):
    amount = serializers.CharField(max_length=20, required=False, allow_blank=True, help_text="Off the subtotal, e.g. '2.00'")
    percent = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0, max_value=100, required=False)

    def validate(self, data):
        if ("amount" in data and data["amount"] not in ("", None)) == ("percent" in data):
            raise serializers.ValidationError("give an amount or a percent")
        return data


class PaymentIn(serializers.Serializer):
    method = serializers.ChoiceField(choices=PaymentMethod.values)
    amount = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    tendered = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True, help_text="Cash handed over")
    reference = serializers.CharField(max_length=200, required=False, allow_null=True, allow_blank=True)


class FulfilIn(serializers.Serializer):
    carrier = serializers.CharField(max_length=60, required=False, allow_blank=True)
    service = serializers.CharField(max_length=60, required=False, allow_blank=True, default="")
    tracking_number = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    cost = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)


class CancelIn(serializers.Serializer):
    reason = serializers.CharField(max_length=500)


class RefundIn(serializers.Serializer):
    amount = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    method = serializers.ChoiceField(choices=PaymentMethod.values, required=False, allow_null=True)
    line_ids = serializers.ListField(child=serializers.CharField(max_length=20), required=False, default=list, max_length=500)
    restock = serializers.BooleanField(default=True)
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class ResolveIn(serializers.Serializer):
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


def _answer(order) -> Response:
    return Response(out(services.order_dict(services.get_order(order.id))))


def _id(order_id: str) -> int:
    return services.get_order(order_id).id


@extend_schema(tags=["orders"], request=OpenIn)
@api_view(["GET", "POST"])
def orders(request: Request) -> Response:
    if request.method == "GET":
        n = limit(request)
        items = services.list_orders(status=request.query_params.get("status") or None, channel=request.query_params.get("channel") or None,
                                     needs_attention=flag(request, "needs_attention"), after_id=cursor(request.query_params.get("cursor")) or None,
                                     limit=n)
        return Response({"items": out(items), "next_cursor": str(items[-1]["id"]) if len(items) == n else None})
    if not SELL().has_permission(request, None):
        raise ApiError(403, "auth.forbidden", "your account cannot make orders")
    body = valid(OpenIn, request)
    acting(request)
    order = services.open_order(body["channel"], fulfilment=body.get("fulfilment"), email=body.get("email") or None, name=body["name"],
                                phone=body["phone"], note=body["note"])
    return Response(out(services.order_dict(order)), status=201)


@extend_schema(tags=["orders"])
@api_view(["GET"])
def order(request: Request, order_id: str) -> Response:
    return Response(out(services.order_dict(services.get_order(order_id))))


@extend_schema(tags=["orders"], request=LineIn)
@api_view(["POST"])
@permission_classes([SELL])
def lines(request: Request, order_id: str) -> Response:
    body = valid(LineIn, request)
    acting(request)
    return _answer(services.add_copy(_id(order_id), body["ref"], price_cents=money(body.get("price"), "price")))


@extend_schema(tags=["orders"])
@api_view(["DELETE"])
@permission_classes([SELL])
def line(request: Request, order_id: str, line_id: str) -> Response:
    if not line_id.isdigit():
        raise ApiError(404, "resource.not_found", f"no line {line_id}")
    acting(request)
    return _answer(services.remove_line(_id(order_id), int(line_id)))


@extend_schema(tags=["orders"], request=DiscountIn)
@api_view(["POST"])
@permission_classes([SELL])
def discount(request: Request, order_id: str) -> Response:
    body = valid(DiscountIn, request)
    found = services.get_order(order_id)
    if "percent" in body:
        cents = int((Decimal(found.subtotal_cents) * body["percent"] / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    else:
        cents = money(body["amount"], "amount") or 0
    acting(request)
    return _answer(services.set_discount(found.id, cents))


@extend_schema(tags=["orders"], request=PaymentIn)
@api_view(["POST"])
@permission_classes([SELL])
def payments(request: Request, order_id: str) -> Response:
    body = valid(PaymentIn, request)
    acting(request)
    services.record_payment(_id(order_id), body["method"], amount_cents=money(body.get("amount"), "amount"),
                            tendered_cents=money(body.get("tendered"), "tendered"), reference=body.get("reference") or None)
    return _answer(services.get_order(order_id))


@extend_schema(tags=["orders"], request=None)
@api_view(["POST"])
@permission_classes([SELL])
def complete(request: Request, order_id: str) -> Response:
    acting(request)
    return _answer(services.complete(_id(order_id)))


@extend_schema(tags=["orders"], request=None)
@api_view(["POST"])
@permission_classes([SELL])
def place(request: Request, order_id: str) -> Response:
    acting(request)
    return _answer(services.place(_id(order_id)))


@extend_schema(tags=["orders"], request=FulfilIn)
@api_view(["POST"])
@permission_classes([SELL])
def fulfil(request: Request, order_id: str) -> Response:
    body = valid(FulfilIn, request)
    acting(request)
    return _answer(services.fulfil(_id(order_id), carrier=body.get("carrier") or None, service=body["service"],
                                   tracking_number=body["tracking_number"], cost_cents=money(body.get("cost"), "cost")))


@extend_schema(tags=["orders"], request=CancelIn)
@api_view(["POST"])
@permission_classes([CHANGE])
def cancel(request: Request, order_id: str) -> Response:
    body = valid(CancelIn, request)
    acting(request)
    return _answer(services.cancel(_id(order_id), reason=body["reason"]))


@extend_schema(tags=["orders"], request=RefundIn)
@api_view(["POST"])
@permission_classes([REFUND])
def refund(request: Request, order_id: str) -> Response:
    body = valid(RefundIn, request)
    ids = []
    for raw in body["line_ids"]:
        if not raw.isdigit():
            raise ApiError(422, "request.invalid", "line ids are numbers", [{"field": "line_ids", "code": "invalid", "message": raw}])
        ids.append(int(raw))
    acting(request)
    services.refund(_id(order_id), amount_cents=money(body.get("amount"), "amount"), method=body.get("method") or None, line_ids=ids,
                    restock=body["restock"], reason=body["reason"])
    return _answer(services.get_order(order_id))


@extend_schema(tags=["orders"], request=ResolveIn)
@api_view(["POST"])
@permission_classes([CHANGE])
def resolve(request: Request, order_id: str) -> Response:
    acting(request)
    return _answer(services.resolve(_id(order_id), valid(ResolveIn, request)["note"]))


@extend_schema(tags=["orders"])
@api_view(["GET"])
@permission_classes([IsStaff])
def till_lookup(request: Request) -> Response:
    """A scan at the till: the copy with this SKU, or the copies on the shelf of the book with this ISBN."""
    return Response({"items": out(services.till_lookup(request.query_params.get("code", "")))})


urlpatterns = [
    path("orders", orders, name="orders"),
    path("orders/<str:order_id>", order, name="order"),
    path("orders/<str:order_id>/lines", lines, name="order-lines"),
    path("orders/<str:order_id>/lines/<str:line_id>", line, name="order-line"),
    path("orders/<str:order_id>/discount", discount, name="order-discount"),
    path("orders/<str:order_id>/payments", payments, name="order-payments"),
    path("orders/<str:order_id>/complete", complete, name="order-complete"),
    path("orders/<str:order_id>/place", place, name="order-place"),
    path("orders/<str:order_id>/fulfil", fulfil, name="order-fulfil"),
    path("orders/<str:order_id>/cancel", cancel, name="order-cancel"),
    path("orders/<str:order_id>/refund", refund, name="order-refund"),
    path("orders/<str:order_id>/resolve", resolve, name="order-resolve"),
    path("till/lookup", till_lookup, name="till-lookup"),
]
