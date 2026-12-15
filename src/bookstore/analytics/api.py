"""``/api/v1/analytics``: the reports on the stock, the sales and the catalog (``analytics.services``)."""

from __future__ import annotations

from typing import Any

from django.urls import path
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from ..core.api import out
from . import services


class BreakdownParams(serializers.Serializer):
    by = serializers.ChoiceField(choices=services.BREAKDOWNS, default="subject")
    limit = serializers.IntegerField(default=25, min_value=1, max_value=200)


class SalesParams(serializers.Serializer):
    period = serializers.ChoiceField(choices=tuple(services.PERIODS), default="month", help_text="A week is an ISO 8601 week")
    limit = serializers.IntegerField(default=24, min_value=1, max_value=366, help_text="The latest periods with a sale")


class SlowParams(serializers.Serializer):
    days = serializers.IntegerField(default=180, min_value=1, help_text="On the shelf at least this long")
    limit = serializers.IntegerField(default=25, min_value=1, max_value=200)


class TopParams(serializers.Serializer):
    days = serializers.IntegerField(required=False, min_value=1, help_text="Sold in the last this many days (default: ever)")
    limit = serializers.IntegerField(default=10, min_value=1, max_value=100)


class LimitParams(serializers.Serializer):
    limit = serializers.IntegerField(default=25, min_value=1, max_value=200)


def params(serializer_class, request: Request) -> dict[str, Any]:
    serializer = serializer_class(data=request.query_params.dict())
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


@extend_schema(tags=["analytics"], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def summary(request: Request) -> Response:
    """Stock, value, sales, intake, the market and catalog quality at a glance."""
    return Response(services.summary())


@extend_schema(tags=["analytics"], parameters=[BreakdownParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def breakdown(request: Request) -> Response:
    """Titles, in-stock copies, stock value, units sold and market value, grouped by one dimension."""
    values = params(BreakdownParams, request)
    return Response({"by": values["by"], "items": services.breakdown(values["by"], limit=values["limit"])})


@extend_schema(tags=["analytics"], parameters=[SalesParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def sales(request: Request) -> Response:
    """Units, revenue and margin per period, oldest first. Cancelled orders and returned copies are not sales."""
    values = params(SalesParams, request)
    return Response({"period": values["period"], "items": services.sales_by_period(period=values["period"], limit=values["limit"])})


@extend_schema(tags=["analytics"], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def aging(request: Request) -> Response:
    """In-stock copies by how long they have been on the shelf."""
    return Response({"items": services.aging()})


@extend_schema(tags=["analytics"], parameters=[SlowParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def slow_movers(request: Request) -> Response:
    """In-stock copies older than `days`, oldest first: candidates for a markdown or the bargain cart."""
    values = params(SlowParams, request)
    return Response({"items": out(services.slow_movers(days=values["days"], limit=values["limit"]))})


@extend_schema(tags=["analytics"], parameters=[TopParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def top_sellers(request: Request) -> Response:
    """The books that sold the most copies, then the most money."""
    values = params(TopParams, request)
    return Response({"items": out(services.top_sellers(days=values.get("days"), limit=values["limit"]))})


@extend_schema(tags=["analytics"], parameters=[LimitParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def sell_through(request: Request) -> Response:
    """Per subject, the share of copies sold: sold / (sold + in stock)."""
    return Response({"items": services.sell_through(limit=params(LimitParams, request)["limit"])})


urlpatterns = [
    path("analytics/summary", summary, name="analytics-summary"),
    path("analytics/breakdown", breakdown, name="analytics-breakdown"),
    path("analytics/sales", sales, name="analytics-sales"),
    path("analytics/aging", aging, name="analytics-aging"),
    path("analytics/slow-movers", slow_movers, name="analytics-slow-movers"),
    path("analytics/top-sellers", top_sellers, name="analytics-top-sellers"),
    path("analytics/sell-through", sell_through, name="analytics-sell-through"),
]
