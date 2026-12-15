"""``/api/v1``: search and browse, and the CSV exports.

``/search`` pages by an opaque offset cursor, not a key (a documented deviation from UPS-BE-03): its
results are ranked by relevance or by a sort the caller picks, and can be grouped (a book listed once per
author or section), so there is no single key to page by. ``/exports/*.csv`` answer CSV, not JSON
(UPS-BE-02's documented deviation): each is a file for a spreadsheet.
"""

from __future__ import annotations

import io
from typing import Any

from django.http import HttpResponse
from django.urls import path
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, renderer_classes
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

from ..core.api import cursor, out
from ..core.errors import ApiError
from . import exports, search


class BookFilters(serializers.Serializer):
    """The filters search and browse share; a parameter wins over the same prefix in ``q``."""

    q = serializers.CharField(required=False, allow_blank=True, default="", max_length=500, trim_whitespace=False,
                              help_text="Words, an ISBN, or prefixes: author: subject: tag: publisher: collection: in: (a shelf) "
                                        "year:1900-1950 value:5-20 status:in_stock rarity:rare")
    author = serializers.CharField(required=False, max_length=300, help_text="Every word in the book's authors, as a prefix")
    subject = serializers.CharField(required=False, max_length=300, help_text="Every word in the book's subjects, as a prefix")
    tag = serializers.CharField(required=False, max_length=100, help_text="A tag; the inventory cards' shelf sections are tags")
    location = serializers.CharField(required=False, max_length=300, help_text="A shelf path: books with a copy there or below it")
    collection = serializers.CharField(required=False, max_length=200)
    publisher = serializers.CharField(required=False, max_length=300, help_text="Every word in the book's publisher, as a prefix")
    binding = serializers.ChoiceField(choices=search.BINDING_FILTERS, required=False, help_text="`unknown`: no binding recorded")
    year_from = serializers.IntegerField(required=False, min_value=0, max_value=9999, help_text="First published in or after")
    year_to = serializers.IntegerField(required=False, min_value=0, max_value=9999, help_text="First published in or before")
    value_from = serializers.IntegerField(required=False, min_value=0,
                                          help_text="Market value at least this, in cents (a value from similar books is none)")
    value_to = serializers.IntegerField(required=False, min_value=0, help_text="Market value at most this, in cents")
    in_stock = serializers.BooleanField(default=False, help_text="Only books with a copy in stock")
    cover = serializers.BooleanField(default=None, allow_null=True, help_text="`true`: with a cover image; `false`: without")
    priced = serializers.BooleanField(default=None, allow_null=True, help_text="`true`: valued from market prices; `false`: not")
    rarity = serializers.ChoiceField(choices=search.RARITIES, required=False,
                                     help_text="`rare`, or `scarce` for rare and scarce: signs read from the market, the editions "
                                               "and the card (not an appraisal)")


class SearchParams(BookFilters):
    sort = serializers.ChoiceField(choices=search.SORTS, required=False,
                                   help_text="Default: `relevance` with words, `value` with a value filter, else `title`")
    order = serializers.ChoiceField(choices=search.ORDERS, required=False,
                                    help_text="Default: `desc` for `value`, `added` and `rarity`, else `asc`; `relevance` is always best "
                                              "first. Books without the sort's field come last")
    group = serializers.ChoiceField(choices=search.GROUPS, required=False,
                                    help_text="List the books in groups, in group order; under `author` and `section` a book is listed "
                                              "once per author or section. The first page carries `groups` with their counts")
    limit = serializers.IntegerField(default=25, min_value=1, max_value=100)
    cursor = serializers.CharField(required=False, max_length=20, help_text="`next_cursor` from the page before")


class BrowseParams(BookFilters):
    limit = serializers.IntegerField(default=60, min_value=1, max_value=500, help_text="Values per facet, most books first")


def params(serializer_class, request: Request) -> dict[str, Any]:
    """The query string, validated (a plain dict, so an absent flag stays absent rather than false)."""
    serializer = serializer_class(data=request.query_params.dict())
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


def book_filters(values: dict[str, Any]) -> search.Query:
    return search.parse(
        values.get("q") or "", author=values.get("author"), subject=values.get("subject"), tag=values.get("tag"),
        location=values.get("location"), collection=values.get("collection"), publisher=values.get("publisher"),
        binding=values.get("binding"), year_from=values.get("year_from"), year_to=values.get("year_to"),
        value_from=values.get("value_from"), value_to=values.get("value_to"), in_stock=values.get("in_stock") or None,
        cover=values.get("cover"), priced=values.get("priced"), rarity=values.get("rarity"),
    )


@extend_schema(tags=["search"], parameters=[SearchParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def search_books(request: Request) -> Response:
    """The catalog's books, matched, filtered, sorted and grouped: Search and Browse both list from here.
    Every word must appear, as a prefix; when none matches exactly, the closest spellings come back with
    `fuzzy` set (and no next page)."""
    values = params(SearchParams, request)
    offset = cursor(values.get("cursor"))
    query = book_filters(values)
    query.sort, query.order, query.group = values.get("sort"), values.get("order"), values.get("group")
    query.limit, query.offset = values["limit"], offset
    result = search.search(query)
    more = offset + len(result["items"]) < result["total"] and not result["fuzzy"]
    return Response({**out(result), "next_cursor": str(offset + query.limit) if more else None})


@extend_schema(tags=["search"], parameters=[BrowseParams], responses={200: OpenApiTypes.OBJECT})
@api_view(["GET"])
def browse(request: Request) -> Response:
    """The catalog's facets with book counts, among the books the filters leave (the whole catalog with none):
    sections, subjects, authors, publishers, decades, collections, bindings, market-value bands, and how many
    books are in stock, have a cover, were priced by the market and read rare or scarce."""
    values = params(BrowseParams, request)
    return Response(search.facets(book_filters(values), limit=values["limit"]))


class CsvRenderer(BaseRenderer):
    """Lets a client that asks for ``text/csv`` get the export (the views answer with the file themselves)."""

    media_type = "text/csv"
    format = "csv"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


EXPORTS = {"books.csv": exports.export_books, "copies.csv": exports.export_copies}


@extend_schema(tags=["exports"], responses={(200, "text/csv"): OpenApiTypes.STR})
@api_view(["GET"])
@renderer_classes([CsvRenderer, JSONRenderer])
def export(request: Request, kind: str) -> HttpResponse:
    """The catalog (`books.csv`) or the copies (`copies.csv`) as a CSV file for a spreadsheet."""
    if kind not in EXPORTS:
        raise ApiError(404, "resource.not_found", "exports are books.csv and copies.csv")
    buffer = io.StringIO()
    EXPORTS[kind](buffer)
    response = HttpResponse(buffer.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{kind}"'
    return response


urlpatterns = [
    path("search", search_books, name="search"),
    path("browse", browse, name="browse"),
    path("exports/<str:kind>", export, name="export"),
]
