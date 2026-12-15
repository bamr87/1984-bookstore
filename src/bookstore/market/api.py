"""``/api/v1``: the open market. A book's estimated retail value and the prices behind it, a refresh of
one book's prices, and the catalog's totals."""

from __future__ import annotations

from django.urls import path
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from ..catalog.api import find_book
from ..conf import current
from ..core.api import acting, limit, out
from ..core.errors import ApiError
from . import services


@extend_schema(tags=["market"], request=None)
@api_view(["GET", "POST"])
def book_market(request: Request, book_id: str) -> Response:
    """GET: a book on the open market: its estimated retail value and how it was reached, the latest price
    from each source for each ISBN behind it, the history of those prices, and the price on its inventory
    card. POST: ask the market sources about this book now (whatever was asked before), then value the
    catalog again."""
    book = find_book(book_id)
    if request.method == "GET":
        return Response(out(services.book_market(book["id"])))
    acting(request)
    settings = current()
    source = services.open_market(settings)
    try:
        if not source.sources:
            raise ApiError(409, "market.unavailable", "; ".join(source.unavailable()) or "no market source is configured")
        result = services.collect(source, book_ids=[book["id"]], mirror=services.open_mirror(settings), refresh=True)
    finally:
        source.close()
    return Response(out({**result, "market": services.book_market(book["id"])}))


@extend_schema(tags=["market"], parameters=[OpenApiParameter("limit", int, description="How many books worth most (1-200, default 20)")])
@api_view(["GET"])
def market_summary(request: Request) -> Response:
    """The catalog on the open market: books valued and on what basis, the total and median value, what each
    source priced, the `limit` books worth most, and the ones that read rare."""
    return Response(out(services.summary(top=limit(request, 20, 200))))


urlpatterns = [
    path("books/<str:book_id>/market", book_market, name="book-market"),
    path("market", market_summary, name="market"),
]
