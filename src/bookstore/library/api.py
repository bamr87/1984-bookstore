"""``/api/v1``: search by meaning, related books and Ask; text from inside the books (ocrmd's exports,
its pages, search inside them) and ocrmd's destination contract (envelope version 1)."""

from __future__ import annotations

from typing import Any

from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from .. import NAME
from ..catalog.api import find_book, valid
from ..catalog.services import get_book
from ..conf import current
from ..core.api import acting, out
from ..core.errors import ApiError
from ..market import services as market
from . import ai
from . import services as booktext

MAX_EXPORT_BYTES = 64 * 1024 * 1024     # an ocrmd export of a whole book is a few MB


def _query(serializer_class, request: Request) -> dict[str, Any]:
    """A GET's query parameters, validated by a serializer (422 with the field when one is wrong)."""
    serializer = serializer_class(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


def _text_error(exc: booktext.BookTextError) -> ApiError:
    details = [{"field": "book", "code": "candidate", "message": f"book {c['id']}: {c['title']} (likeness {c['score']})"}
               for c in exc.candidates]
    return ApiError(422, "text.which_book" if exc.candidates else "text.invalid", str(exc), details)


def _rerank(book_id: int) -> dict[str, Any] | None:
    """A copyright page is edition evidence: rank the book's editions again when the mirror is here."""
    mirror = market.open_mirror(current())
    if mirror is None:
        return None
    from ..enrich.editions import enrich_book

    return enrich_book(mirror, book_id)


# ---------------------------------------------------------------- by meaning, related, Ask

class SemanticIn(serializers.Serializer):
    q = serializers.CharField(min_length=2, max_length=500)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=20)


class RelatedIn(serializers.Serializer):
    limit = serializers.IntegerField(min_value=1, max_value=50, default=8)


class AskIn(serializers.Serializer):
    question = serializers.CharField(min_length=3, max_length=1000)


@extend_schema(tags=["search"], parameters=[SemanticIn])
@api_view(["GET"])
def semantic(request: Request) -> Response:
    """Books by meaning: the query's embedding against every book's (needs BOOKSTORE_OLLAMA_URL and `bookstore embed`)."""
    params = _query(SemanticIn, request)
    model = ai.ollama()
    return Response({"items": out(ai.semantic_search(model, params["q"], limit=params["limit"])), "query": params["q"],
                     "model": model.embed_model})


@extend_schema(tags=["search"], parameters=[RelatedIn])
@api_view(["GET"])
def related(request: Request, book_id: str) -> Response:
    """Books in the shop near this one: shared authors, subjects and shelves, and close embeddings."""
    book = find_book(book_id)
    params = _query(RelatedIn, request)
    return Response({"items": out(ai.related(book["id"], limit=params["limit"], model=current().embed_model))})


@extend_schema(tags=["search"], request=AskIn)
@api_view(["POST"])
@throttle_classes([ScopedRateThrottle])
def ask(request: Request) -> Response:
    """A question answered from the catalog by the local chat model, citing the books it used (and the
    passages from their pages it drew on)."""
    question = valid(AskIn, request)["question"]
    return Response(out(ai.ask(ai.ollama(), question)))


ask.cls.throttle_scope = "ask"   # a question runs the chat model: DEFAULT_THROTTLE_RATES["ask"]


# ---------------------------------------------------------------- text from inside the books

class PagesIn(serializers.Serializer):
    start = serializers.IntegerField(min_value=0, required=False)
    end = serializers.IntegerField(min_value=0, required=False)
    chapter = serializers.IntegerField(min_value=0, required=False, help_text="A chapter's ordinal (0 is the front matter, when there is one)")
    text = serializers.CharField(max_length=20, required=False, help_text="Which scanned document (text_id), when a book has several")
    limit = serializers.IntegerField(min_value=1, max_value=booktext.MAX_PAGES_READ, default=booktext.MAX_PAGES_READ)


class ExportIn(serializers.Serializer):
    export = serializers.FileField(help_text="An ocrmd export: `ocrmd export --format json` or `jsonl`")


class InsideIn(serializers.Serializer):
    q = serializers.CharField(min_length=2, max_length=500)
    book = serializers.CharField(max_length=20, required=False, help_text="Only inside this book")
    mode = serializers.ChoiceField(choices=["words", "meaning"], default="words")
    limit = serializers.IntegerField(min_value=1, max_value=100, default=20)
    cursor = serializers.CharField(max_length=20, required=False)


@extend_schema(tags=["text"], request=ExportIn, responses={200: dict, 201: dict})
@api_view(["GET", "POST"])
def book_text(request: Request, book_id: str) -> Response:
    """GET: what is known from inside a book: each scanned document, its chapters, its copyright page.
    POST (multipart, `export`): attach a book's scanned pages from an ocrmd export, replacing an earlier
    import of the same document; with the Open Library mirror, its editions are ranked again."""
    book = find_book(book_id)
    if request.method == "GET":
        return Response(out(booktext.contents(book["id"])))
    upload = request.FILES.get("export")
    if upload is not None and upload.size > MAX_EXPORT_BYTES:
        raise ApiError(413, "text.too_large", f"the export is larger than {MAX_EXPORT_BYTES // (1024 * 1024)} MB")
    upload = valid(ExportIn, request)["export"]
    try:
        doc = booktext.parse_export(upload.read().decode("utf-8"), upload.name or "")
    except UnicodeDecodeError as exc:
        raise ApiError(422, "text.invalid", "the export is not UTF-8 text") from exc
    except booktext.BookTextError as exc:
        raise _text_error(exc) from exc
    acting(request)
    try:
        result = booktext.attach(book["id"], doc)
    except booktext.BookTextError as exc:
        raise _text_error(exc) from exc
    ranked = _rerank(book["id"])
    return Response(out({**result, "probable_isbn": (ranked or {}).get("probable_isbn")}), status=201)


@extend_schema(tags=["text"], parameters=[PagesIn])
@api_view(["GET"])
def book_pages(request: Request, book_id: str) -> Response:
    """A run of a book's pages as plain text, at most 20 at a time; `more_from` says where the next run starts."""
    book = find_book(book_id)
    params = _query(PagesIn, request)
    text = params.get("text")
    try:
        return Response(out(booktext.read_pages(book["id"], start=params.get("start"), end=params.get("end"), chapter=params.get("chapter"),
                                                text_id=int(text) if text and text.isdigit() else None, limit=params["limit"])))
    except booktext.BookTextError as exc:
        raise ApiError(404, "resource.not_found", str(exc)) from exc


@extend_schema(tags=["text"])
@api_view(["DELETE"])
def remove_text(request: Request, book_id: str, document: str) -> Response:
    """Detach a scanned document (its pages, chapters and page embeddings) from a book."""
    book = find_book(book_id)
    acting(request)
    try:
        booktext.detach(book["id"], document)
    except booktext.BookTextError as exc:
        raise ApiError(404, "resource.not_found", str(exc)) from exc
    return Response(status=204)


@extend_schema(tags=["search"], parameters=[InsideIn])
@api_view(["GET"])
def search_inside(request: Request) -> Response:
    """Pages inside the books: every word (by its English stem; quoted phrases, `or` and `-word` work), or by
    meaning (needs `bookstore embed`). Snippets mark matched words with U+0002 and U+0003."""
    params = _query(InsideIn, request)
    book_id = find_book(params["book"])["id"] if params.get("book") else None
    if params["mode"] == "meaning":
        model = ai.ollama()
        return Response({"items": out(ai.semantic_inside(model, params["q"], limit=params["limit"], book_id=book_id)), "next_cursor": None,
                         "model": model.embed_model})
    cursor = params.get("cursor") or ""
    offset = int(cursor) if cursor.isdigit() else 0
    return Response(out(booktext.search_inside(params["q"], book_id=book_id, limit=params["limit"], offset=offset)))


# ---------------------------------------------------------------- ocrmd's destination contract

class AuthorField(serializers.JSONField):
    """A document's author: a name, a list of names, or nothing."""

    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if value is None or isinstance(value, str) and len(value) <= 300:
            return value
        if isinstance(value, list) and len(value) <= 20 and all(isinstance(v, str) and len(v) <= 300 for v in value):
            return value
        raise serializers.ValidationError("a name, or a list of up to 20 names")


class YearField(serializers.JSONField):
    """A document's year: a number or text (``"c. 1970"``), or nothing."""

    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if value is None or isinstance(value, int) and not isinstance(value, bool) or isinstance(value, str) and len(value) <= 40:
            return value
        raise serializers.ValidationError("a year, as a number or short text")


class OcrmdProvenance(serializers.Serializer):
    """Where a page sent from ocrmd came from."""

    document = serializers.CharField(min_length=1, max_length=200)
    page = serializers.IntegerField(min_value=0, max_value=1_000_000)
    page_id = serializers.CharField(max_length=80, required=False, allow_null=True, allow_blank=True)
    page_label = serializers.CharField(max_length=40, required=False, allow_null=True, allow_blank=True)
    status = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    agreement = serializers.FloatField(required=False, allow_null=True)
    context = serializers.DictField(required=False, allow_null=True)


class OcrmdDocument(serializers.Serializer):
    """The document's catalogue entry (ocrmd's ``document.yaml``); other keys are kept with it."""

    slug = serializers.CharField(min_length=1, max_length=200)
    title = serializers.CharField(max_length=500, required=False, allow_null=True, allow_blank=True)
    author = AuthorField(required=False, allow_null=True)
    year = YearField(required=False, allow_null=True)
    isbn = serializers.CharField(max_length=40, required=False, allow_null=True, allow_blank=True)


class OcrmdEnvelope(serializers.Serializer):
    """What ocrmd's ``send`` posts: the page's reconciled Markdown, its provenance, the document's
    catalogue entry, and the options the operator chose."""

    ocrmd = serializers.IntegerField(min_value=1, max_value=1)
    kind = serializers.CharField(max_length=20, default="page")
    text = serializers.CharField(max_length=500_000, allow_blank=True, trim_whitespace=False)
    provenance = OcrmdProvenance()
    document = OcrmdDocument()
    options = serializers.DictField(required=False, default=dict)


DESCRIPTOR = {
    "ocrmd_sink": 1, "name": NAME,
    "description": "File this page as text from inside one of the shop's books (a copyright page becomes edition evidence)",
    "accepts": ["page"],
    "options": [
        {"key": "book", "label": "Book id", "type": "integer", "help": f"The book this page is from (its id in {NAME})"},
        {"key": "isbn", "label": "or its ISBN", "type": "string", "help": "Used when no book id is given"},
    ],
}


@extend_schema(tags=["integrations"], request=OcrmdEnvelope, responses={200: dict})
@api_view(["GET", "POST"])
def ocrmd(request: Request) -> Response:
    """GET: ocrmd's destination descriptor: configure this URL as a `[[sinks]]` entry in ocrmd.toml (with an
    API key) and a page's Send button files it under a book here. POST: a page from ocrmd's Send, stored
    under the book the options (or the document's ISBN, or an earlier import of the same document) name; a
    copyright page ranks the book's editions again."""
    if request.method == "GET":
        return Response(DESCRIPTOR)
    body = valid(OcrmdEnvelope, request)
    if body["kind"] != "page":
        raise ApiError(422, "text.invalid", f"{NAME} takes whole pages, not regions")
    prov = body["provenance"]
    raw_document = request.data.get("document") if isinstance(request.data.get("document"), dict) else {}
    docmeta = {**raw_document, **body["document"]}
    raw_context = request.data.get("context")
    context = prov.get("context") or (raw_context if isinstance(raw_context, dict) else {})
    page = booktext.page_record(prov["page"], page_id=prov.get("page_id"), label=prov.get("page_label"), status=prov.get("status"),
                                context=context, agreement=prov.get("agreement"), kind=None, markdown=body["text"])
    opts = body["options"] or {}
    raw_book = opts.get("book")
    acting(request)
    try:
        book_id = booktext.resolve_book(booktext.Document(body["document"]["slug"], docmeta),
                                        book_id=int(raw_book) if str(raw_book or "").strip().isdigit() else None,
                                        isbn=str(opts["isbn"])[:40] if opts.get("isbn") else None)
        result = booktext.add_page(book_id, body["document"]["slug"], docmeta, page)
    except booktext.BookTextError as exc:
        raise _text_error(exc) from exc
    ranked = _rerank(book_id) if result.get("role") == "copyright" and result["status"] != "unchanged" else None
    title = (get_book(book_id) or {}).get("title")
    where = f"page {prov['page']}" + (f" (p. {prov['page_label']})" if prov.get("page_label") else "")
    warnings = []
    if page["status"] not in booktext.TRUSTED:
        warnings.append(f"the page is {page['status']}: it is searchable now, but nothing on it counts as edition evidence "
                        f"until OCR and the model agree on it (ocrmd verify)")
    if page["unresolved"]:
        warnings.append(f"{page['unresolved']} disagreement(s) are unresolved; their text is kept but not trusted")
    detail = ", ".join(x for x in (
        "copyright page" if result.get("role") == "copyright" else None,
        f"ISBN printed: {', '.join(result.get('printed_isbns') or [])}" if result.get("printed_isbns") else None,
        f"probable edition ISBN {ranked['probable_isbn']}" if ranked and ranked.get("probable_isbn") else None) if x)
    return Response({"summary": f"{where} {result['status']} under book {book_id}: {title}",
                     "items": [{"id": f"book-{book_id}-page-{prov['page']}", "title": title, "detail": detail, "status": result["status"]}],
                     "warnings": warnings, "book_id": str(book_id)})


urlpatterns = [
    path("search/semantic", semantic, name="search-semantic"),
    path("search/inside", search_inside, name="search-inside"),
    path("books/<str:book_id>/related", related, name="book-related"),
    path("ask", ask, name="ask"),
    path("books/<str:book_id>/text", book_text, name="book-text"),
    path("books/<str:book_id>/text/<str:document>", remove_text, name="book-text-document"),
    path("books/<str:book_id>/pages", book_pages, name="book-pages"),
    path("integrations/ocrmd", ocrmd, name="integrations-ocrmd"),
]

