"""``/api/v1``: scanning and the review queue (``/scans``), and confirming a book's edition.

A scan by code or title is recorded and matched in the request, as at the counter. A photo is checked
(type, size, format from its bytes), its barcodes read, and the photo kept with each scan it made. Each
request asks the providers through a ``Lookup`` of its own (the pace between requests is the process's).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from django.core.files.storage import default_storage
from django.http import FileResponse
from django.urls import path
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, parser_classes, renderer_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

from ..conf import current
from ..core import isbn as isbnlib
from ..core.api import acting, cursor, limit, money, out, page
from ..core.errors import ApiError
from ..core.records import Observation
from ..enrich.providers import Lookup
from ..inventory.services import CONDITIONS
from . import services as intake
from .models import Scan, ScanStatus
from .transfer import condition

PHOTO_TYPES = ("image/jpeg", "image/png", "image/webp", "image/heic", "image/gif", "image/bmp", "image/tiff")
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
               ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff"}
EDITION_ID = re.compile(r"OL\d+M")


class ImageRenderer(BaseRenderer):
    """Lets a client that asks for an image (``Accept: image/*``) have one; the view answers with the file itself."""

    media_type = "image/*"
    format = "image"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


def _condition(value: str | None) -> str | None:
    """A condition as inventory names it ("Very Good" -> very_good), checked here rather than at acceptance."""
    try:
        return condition(value)
    except ValueError:
        raise serializers.ValidationError(f"condition must be one of: {', '.join(CONDITIONS)}") from None


class ScanIn(serializers.Serializer):
    code = serializers.CharField(max_length=40, required=False, allow_null=True, allow_blank=True, help_text="An ISBN or a barcode payload")
    title = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)
    authors = serializers.ListField(child=serializers.CharField(max_length=300), max_length=20, required=False, default=list)
    receive = serializers.IntegerField(min_value=0, max_value=500, required=False, default=0)
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    cost = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    condition = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    location = serializers.CharField(max_length=300, required=False, allow_null=True, allow_blank=True)

    def validate_condition(self, value: str | None) -> str | None:
        return _condition(value)


class ScanPhotoIn(serializers.Serializer):
    image = serializers.FileField()
    receive = serializers.IntegerField(min_value=0, max_value=500, required=False, default=0)
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    condition = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    location = serializers.CharField(max_length=300, required=False, allow_null=True, allow_blank=True)

    def validate_condition(self, value: str | None) -> str | None:
        return _condition(value)


class ScanAcceptIn(serializers.Serializer):
    candidate = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    receive = serializers.IntegerField(min_value=0, max_value=500, required=False, allow_null=True)
    title = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)
    authors = serializers.ListField(child=serializers.CharField(max_length=300), max_length=20, required=False, allow_null=True)
    isbn = serializers.CharField(max_length=40, required=False, allow_null=True, allow_blank=True)


class ScanBulkAcceptIn(serializers.Serializer):
    min_score = serializers.FloatField(min_value=0.5, max_value=1.0)
    limit = serializers.IntegerField(min_value=1, max_value=5000, required=False, allow_null=True)
    apply = serializers.BooleanField(required=False, default=False)


class ScanNoteIn(serializers.Serializer):
    note = serializers.CharField(max_length=1000, required=False, allow_null=True, allow_blank=True)


def valid(serializer_class, request: Request) -> dict[str, Any]:
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


def _scan_id(scan_id: str) -> int:
    if not scan_id.isdigit():
        raise ApiError(404, "resource.not_found", f"no scan {scan_id}")
    return int(scan_id)


def _observation(source: str, *, code: str | None = None, title: str | None = None, authors: list[str] | None = None, receive: int = 0,
                 price: str | None = None, cost: str | None = None, condition: str | None = None, location: str | None = None) -> Observation:
    isbn = isbnlib.from_barcode(code) if code else None
    if code and not isbn:
        raise ApiError(422, "scan.not_an_isbn", f"{code!r} is not a valid ISBN or book barcode",
                       [{"field": "code", "code": "invalid", "message": "checksum or length is wrong"}])
    title = (title or "").strip() or None
    if not (isbn or title):
        raise ApiError(422, "request.invalid", "give a code (ISBN) or a title",
                       [{"field": "code", "code": "required", "message": "give a code or a title"}])
    return Observation(
        source=source, isbn=isbn, title=title, authors=[a.strip() for a in authors or [] if a.strip()], receive=receive,
        price_cents=money(price or None, "price"), cost_cents=money(cost or None, "cost"),
        condition=condition, location=(location or "").strip() or None,
    )


@extend_schema(methods=["GET"], tags=["scans"], parameters=[
    OpenApiParameter("status", str, enum=list(ScanStatus.values)), OpenApiParameter("source", str),
    OpenApiParameter("limit", int), OpenApiParameter("cursor", str)])
@extend_schema(methods=["POST"], tags=["scans"], request=ScanIn)
@api_view(["GET", "POST"])
def scans(request: Request) -> Response:
    if request.method == "GET":
        n = limit(request)
        status = request.query_params.get("status") or None
        if status and status not in ScanStatus.values:
            raise ApiError(422, "request.invalid", f"status must be one of: {', '.join(ScanStatus.values)}",
                           [{"field": "status", "code": "invalid_choice", "message": "not a scan status"}])
        items = intake.list_scans(status=status, source=request.query_params.get("source") or None,
                                  after_id=cursor(request.query_params.get("cursor")), limit=n)
        return Response(page(items, n))
    body = valid(ScanIn, request)
    obs = _observation("web", **body)
    acting(request)
    settings = current()
    with Lookup(settings) as lookup:
        return Response(out(intake.ingest(settings, lookup, obs)), status=201)


@extend_schema(tags=["scans"], request={"multipart/form-data": ScanPhotoIn})
@api_view(["POST"])
@parser_classes([MultiPartParser, FormParser])
def scan_photo(request: Request) -> Response:
    """A photo of a book's barcode: every ISBN in it is scanned, and the photo kept with each scan."""
    from ..scan.barcode import FORMATS, MAX_IMAGE_BYTES, ScanDependencyError, image_format, read_isbns

    upload = request.data.get("image")
    if upload is not None and getattr(upload, "content_type", None) not in PHOTO_TYPES:
        raise ApiError(415, "scan.unsupported_image", "upload a JPEG, PNG or WebP photo of the barcode")
    if upload is not None and upload.size > MAX_IMAGE_BYTES:
        raise ApiError(413, "scan.image_too_large", "the image is larger than 15 MB")
    body = valid(ScanPhotoIn, request)
    data = body.pop("image").read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ApiError(413, "scan.image_too_large", "the image is larger than 15 MB")
    try:
        kind = image_format(data)
        isbns = read_isbns(data)
    except ScanDependencyError as exc:
        raise ApiError(501, "scan.unavailable", str(exc)) from exc
    except Exception as exc:  # Pillow raises many types for a file it cannot read (and ValueError for one too big)
        raise ApiError(422, "scan.unreadable_image", f"could not read the image: {exc if isinstance(exc, ValueError) else type(exc).__name__}") from exc
    observations = [_observation("image", code=code, **body) for code in isbns]
    acting(request)
    results = []
    if observations:
        stored = intake.store_photo(data, FORMATS[kind])
        settings = current()
        with Lookup(settings) as lookup:
            results = [intake.ingest(settings, lookup, obs, image=stored) for obs in observations]
    return Response({"isbns": isbns, "items": out(results)}, status=201)


@extend_schema(tags=["scans"], request=ScanBulkAcceptIn)
@api_view(["POST"])
def accept_best(request: Request) -> Response:
    body = valid(ScanBulkAcceptIn, request)
    acting(request)
    plan = intake.accept_best(min_score=body["min_score"], limit=body.get("limit"), apply=body["apply"])
    return Response({"applied": body["apply"], "items": out(plan)})


@extend_schema(tags=["scans"])
@api_view(["GET"])
def scan(request: Request, scan_id: str) -> Response:
    return Response(out(intake.get_scan(_scan_id(scan_id))))


@extend_schema(tags=["scans"], responses={(200, "image/*"): OpenApiTypes.BINARY})
@api_view(["GET"])
@renderer_classes([JSONRenderer, ImageRenderer])
def scan_image(request: Request, scan_id: str) -> FileResponse:
    """The photo a scan was read from, or the page image of a digitized inventory card (needs BOOKSTORE_CARD_IMAGES)."""
    found = Scan.objects.filter(id=_scan_id(scan_id)).first()
    if found is None:
        raise ApiError(404, "resource.not_found", f"no scan {scan_id}")
    missing = ApiError(404, "resource.not_found", f"scan {scan_id} has no image here")
    if found.image:
        suffix = Path(found.image.name).suffix.lower()
        if suffix not in IMAGE_TYPES or not default_storage.exists(found.image.name):
            raise missing
        return _image(default_storage.open(found.image.name, "rb"), IMAGE_TYPES[suffix])
    name = found.raw.get("image") if isinstance(found.raw, dict) else None
    root = current().card_images
    if not isinstance(name, str) or not name or root is None:
        raise missing
    root = root.resolve()
    where = (root / name).resolve()
    if not where.is_relative_to(root) or not where.is_file() or where.suffix.lower() not in IMAGE_TYPES:
        raise missing
    return _image(where.open("rb"), IMAGE_TYPES[where.suffix.lower()])


def _image(handle, content_type: str) -> FileResponse:
    response = FileResponse(handle, content_type=content_type)
    response["Cache-Control"] = "private, max-age=86400"   # staff-only: never in a shared cache
    return response


@extend_schema(tags=["scans"], request=ScanAcceptIn)
@api_view(["POST"])
def accept(request: Request, scan_id: str) -> Response:
    body = valid(ScanAcceptIn, request)
    isbn = isbnlib.normalize(body.get("isbn")) if body.get("isbn") else None
    if body.get("isbn") and not isbn:
        raise ApiError(422, "request.invalid", f"not a valid ISBN: {body['isbn']}",
                       [{"field": "isbn", "code": "invalid", "message": "checksum or length is wrong"}])
    manual = {k: v for k, v in {"title": body.get("title"), "authors": body.get("authors"), "isbn": isbn}.items() if v}
    acting(request)
    return Response(out(intake.accept(_scan_id(scan_id), candidate=body.get("candidate"), manual=manual or None, receive=body.get("receive"))))


@extend_schema(tags=["scans"], request=ScanNoteIn)
@api_view(["POST"])
def reject(request: Request, scan_id: str) -> Response:
    note = valid(ScanNoteIn, request).get("note") or None
    acting(request)
    return Response(out(intake.reject(_scan_id(scan_id), note)))


@extend_schema(tags=["scans"], request=None)
@api_view(["POST"])
def retry(request: Request, scan_id: str) -> Response:
    acting(request)
    settings = current()
    with Lookup(settings) as lookup:
        return Response(out(intake.retry(settings, lookup, _scan_id(scan_id))))


@extend_schema(tags=["books"], request=None)
@api_view(["POST"])
def confirm_edition(request: Request, book_id: str, edition_id: str) -> Response:
    """A person confirms one of the book's ranked editions: it becomes the book's ISBN, publisher and year."""
    from ..catalog.api import book_detail, find_book
    from ..enrich.editions import confirm_edition as confirm

    book = find_book(book_id)
    if not EDITION_ID.fullmatch(edition_id):
        raise ApiError(422, "request.invalid", "an edition id looks like OL123M",
                       [{"field": "edition_id", "code": "invalid", "message": "not an Open Library edition id"}])
    acting(request)
    confirm(book["id"], edition_id)
    return Response(out(book_detail(book["id"])))


urlpatterns = [
    path("scans", scans, name="scans"),
    path("scans/image", scan_photo, name="scan-photo"),
    path("scans/accept-best", accept_best, name="scans-accept-best"),
    path("scans/<str:scan_id>", scan, name="scan"),
    path("scans/<str:scan_id>/image", scan_image, name="scan-image"),
    path("scans/<str:scan_id>/accept", accept, name="scan-accept"),
    path("scans/<str:scan_id>/reject", reject, name="scan-reject"),
    path("scans/<str:scan_id>/retry", retry, name="scan-retry"),
    path("books/<str:book_id>/editions/<str:edition_id>/confirm", confirm_edition, name="book-edition-confirm"),
]
