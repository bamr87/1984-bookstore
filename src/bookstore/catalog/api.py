"""``/api/v1``: books, tags, collections, duplicates and merging, and the audit trail."""

from __future__ import annotations

from typing import Any

from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.request import Request
from rest_framework.response import Response

from ..core.api import acting, cursor, limit, out, page
from ..core.errors import ApiError
from ..inventory import services as inventory
from . import organize, services
from .models import BINDINGS


class BookIn(serializers.Serializer):
    title = serializers.CharField(max_length=500)
    authors = serializers.ListField(child=serializers.CharField(max_length=300), max_length=20, required=False, default=list)
    isbn = serializers.CharField(max_length=40, required=False, allow_null=True)
    subtitle = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)
    publisher = serializers.CharField(max_length=300, required=False, allow_null=True, allow_blank=True)
    published_year = serializers.IntegerField(min_value=1400, max_value=2100, required=False, allow_null=True)
    pages = serializers.IntegerField(min_value=1, max_value=100000, required=False, allow_null=True)
    language = serializers.CharField(max_length=20, required=False, allow_null=True)
    binding = serializers.ChoiceField(choices=BINDINGS, required=False, allow_null=True)
    description = serializers.CharField(max_length=20000, required=False, allow_null=True, allow_blank=True)
    subjects = serializers.ListField(child=serializers.CharField(max_length=300), max_length=40, required=False, default=list)


class BookPatch(BookIn):
    title = serializers.CharField(max_length=500, required=False)
    authors = serializers.ListField(child=serializers.CharField(max_length=300), max_length=20, required=False)
    subjects = serializers.ListField(child=serializers.CharField(max_length=300), max_length=40, required=False)
    verified = serializers.BooleanField(required=False)


class TagsIn(serializers.Serializer):
    tags = serializers.ListField(child=serializers.CharField(max_length=100), min_length=1, max_length=50)


class MergeIn(serializers.Serializer):
    drop_id = serializers.CharField(max_length=20)


class CollectionIn(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    description = serializers.CharField(max_length=2000, required=False, allow_null=True, allow_blank=True)
    public = serializers.BooleanField(required=False, allow_null=True, default=None)


class CollectionBooksIn(serializers.Serializer):
    book_ids = serializers.ListField(child=serializers.CharField(max_length=20), min_length=1, max_length=500)


def valid(serializer_class, request: Request, *, partial: bool = False) -> dict[str, Any]:
    serializer = serializer_class(data=request.data, partial=partial)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


def find_book(book_id: str | int) -> dict[str, Any]:
    text = str(book_id)
    book = services.get_book(int(text)) if text.isdigit() else None
    if book is None:
        raise ApiError(404, "resource.not_found", f"no book {book_id}")
    return book


def book_detail(book_id: int | str) -> dict[str, Any]:
    """A book with everything its page shows: copies, ranked editions, inventory cards, value and rarity."""
    from ..enrich.editions import editions_of
    from ..market.rarity import rarity_of
    from ..market.services import value_of
    from ..scan.cards import cards_of_book

    book = find_book(book_id)
    book["copies"] = inventory.list_copies(book_id=book["id"], limit=500)
    book["editions"] = editions_of(book["id"])
    book["cards"] = cards_of_book(book["id"])
    value = value_of(book["id"])
    book["value"] = {k: v for k, v in value.items() if k != "detail"} if value else None
    book["rarity"] = rarity_of(book["id"])
    return book


@extend_schema(tags=["books"], request=BookIn)
@api_view(["GET", "POST"])
def books(request: Request) -> Response:
    if request.method == "GET":
        n = limit(request)
        return Response(page(services.list_books(after_id=cursor(request.query_params.get("cursor")), limit=n), n))
    acting(request)
    book_id = services.add_book(**{k: v for k, v in valid(BookIn, request).items() if v is not None})
    return Response(out(services.get_book(book_id)), status=201)


@extend_schema(tags=["books"], request=BookPatch)
@api_view(["GET", "PATCH", "DELETE"])
def book(request: Request, book_id: str) -> Response:
    if request.method == "GET":
        return Response(out(book_detail(book_id)))
    found = find_book(book_id)
    acting(request)
    if request.method == "DELETE":
        services.delete_book(found["id"])
        return Response(status=204)
    fields = valid(BookPatch, request, partial=True)
    if "isbn" in fields:
        fields["isbn13"] = fields.pop("isbn")
    return Response(out(services.update_book(found["id"], **fields)))


@extend_schema(tags=["organize"], request=TagsIn)
@api_view(["POST"])
def book_tags(request: Request, book_id: str) -> Response:
    acting(request)
    return Response({"tags": organize.tag(find_book(book_id)["id"], *valid(TagsIn, request)["tags"])})


@extend_schema(tags=["organize"])
@api_view(["DELETE"])
def book_tag(request: Request, book_id: str, tag: str) -> Response:
    acting(request)
    return Response({"tags": organize.untag(find_book(book_id)["id"], tag)})


@extend_schema(tags=["inventory"])
@api_view(["GET"])
def book_history(request: Request, book_id: str) -> Response:
    return Response({"items": out(inventory.history(book_id=find_book(book_id)["id"], limit=limit(request, 100, 500)))})


@extend_schema(tags=["books"], request=MergeIn)
@api_view(["POST"])
def merge(request: Request, book_id: str) -> Response:
    keep = find_book(book_id)
    drop = find_book(valid(MergeIn, request)["drop_id"])
    acting(request)
    return Response(out(services.merge_books(keep["id"], drop["id"])))


@extend_schema(tags=["books"])
@api_view(["GET"])
def duplicates(request: Request) -> Response:
    return Response({"items": out(services.duplicates())})


@extend_schema(tags=["organize"])
@api_view(["GET"])
def tags(request: Request) -> Response:
    return Response({"items": organize.all_tags()})


@extend_schema(tags=["organize"], request=CollectionIn)
@api_view(["GET", "POST"])
def collections(request: Request) -> Response:
    if request.method == "GET":
        return Response({"items": out(organize.collections())})
    acting(request)
    body = valid(CollectionIn, request)
    return Response(out(organize.create_collection(body["name"], body.get("description"), public=body.get("public"))), status=201)


@extend_schema(tags=["organize"])
@api_view(["GET"])
def collection(request: Request, name: str) -> Response:
    return Response(out(organize.collection(name)))


@extend_schema(tags=["organize"], request=CollectionBooksIn)
@api_view(["POST"])
def collection_books(request: Request, name: str) -> Response:
    ids = [find_book(b)["id"] for b in valid(CollectionBooksIn, request)["book_ids"]]
    acting(request)
    return Response(out(organize.add_to_collection(name, *ids)))


@extend_schema(tags=["inventory"])
@api_view(["GET"])
def events(request: Request) -> Response:
    return Response({"items": out(inventory.history(limit=limit(request, 100, 500)))})


urlpatterns = [
    path("books", books, name="books"),
    path("books/<str:book_id>", book, name="book"),
    path("books/<str:book_id>/tags", book_tags, name="book-tags"),
    path("books/<str:book_id>/tags/<str:tag>", book_tag, name="book-tag"),
    path("books/<str:book_id>/history", book_history, name="book-history"),
    path("books/<str:book_id>/merge", merge, name="book-merge"),
    path("duplicates", duplicates, name="duplicates"),
    path("tags", tags, name="tags"),
    path("collections", collections, name="collections"),
    path("collections/<str:name>", collection, name="collection"),
    path("collections/<str:name>/books", collection_books, name="collection-books"),
    path("events", events, name="events"),
]
