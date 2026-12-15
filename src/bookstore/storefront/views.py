"""The storefront and library: server-rendered pages that work without JavaScript, under the site's CSP.

Every page extends ``storefront/frame.html`` (the masthead, the navigation and the footer). Values go into
templates as text (Django's autoescaping); the only markup a view builds is the JSON-LD of a book, escaped
so it cannot close its script element. Pages that change something take a POST with the CSRF token.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlencode

import stripe
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import Q
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.template import loader
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST, require_safe

from .. import NAME
from ..conf import current
from ..core.errors import error_response
from ..core.llm import AIUnavailable
from ..library import services as booktext
from ..sales import services as sales
from ..sales.models import Order, OrderStatus
from . import ask as asking
from . import cart as carts
from . import checkout, emails, limits, public, wants
from .models import WantedBook

log = logging.getLogger("bookstore.storefront")
INSIDE_LIMITS = [limits.Limit(30, 60), limits.Limit(600, 86400)]
WANT_LIMITS = [limits.Limit(10, 3600)]
SESSION_ID = re.compile(r"^cs_[A-Za-z0-9_]{1,250}$")
WEBHOOK_MAX_BYTES = 512 * 1024


def _absolute(path: str) -> str:
    return current().site_url + path


def _link(params: dict[str, str], **changes: Any) -> str:
    """The current listing's query string with ``changes`` (None drops a parameter; any change starts again at page 1)."""
    out = {k: v for k, v in params.items() if v not in (None, "") and k != "page"}
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = str(value)
    return "?" + urlencode(out) if out else "?"


def _pages(params: dict[str, str], page: int, pages: int) -> dict[str, Any]:
    return {"page": page, "pages": pages, "previous": _link(params, page=page - 1) if page > 1 else None,
            "next": _link(params, page=page + 1) if page < pages else None}


def _page_number(request: HttpRequest, high: int = public.MAX_PAGE) -> int:
    try:
        number = int(request.GET.get("page") or 1)
    except ValueError:
        return 1
    return min(max(number, 1), high)


def limited(request: HttpRequest, wait: int) -> HttpResponse:
    minutes = max(1, -(-wait // 60))
    response = render(request, "storefront/limited.html", {"minutes": minutes}, status=429)
    response["Retry-After"] = str(wait)
    return response


# ---------------------------------------------------------------- the library's pages

@require_safe
def home(request: HttpRequest) -> HttpResponse:
    data = cache.get("storefront:home")
    if data is None:
        data = public.home()
        cache.set("storefront:home", data, 120)
    return render(request, "storefront/home.html", {**data, "canonical": _absolute("/")})


@require_safe
def books(request: HttpRequest) -> HttpResponse:
    params = {k: v for k, v in request.GET.items() if isinstance(v, str)}
    if request.path == reverse("storefront:search") and not params.get("q", "").strip():
        rest = {k: v for k, v in params.items() if k != "q"}
        return redirect(reverse("storefront:books") + (f"?{urlencode(rest)}" if rest else ""))
    found = public.browse(params)
    filters = found["filters"]
    facets = found["facets"]
    groups = [
        ("Sections", [{"label": f["value"], "count": f["books"], "url": _link(params, tag=f["value"])} for f in facets["sections"]]),
        ("Subjects", [{"label": f["value"], "count": f["books"], "url": _link(params, subject=f["value"])} for f in facets["subjects"]]),
        ("Authors", [{"label": f["value"], "count": f["books"], "url": _link(params, author=f["value"])} for f in facets["authors"]]),
        ("Decades", [{"label": f"{f['value']}s", "count": f["books"], "url": _link(params, year_from=f["value"], year_to=f["value"] + 9)}
                     for f in facets["decades"]]),
        ("Bindings", [{"label": f["value"].replace("_", " "), "count": f["books"], "url": _link(params, binding=f["value"])}
                      for f in facets["bindings"]]),
        ("Collections", [{"label": f["value"], "count": f["books"], "url": _link(params, collection=f["value"])} for f in facets["collections"]]),
    ]
    names = {"text": "Words", "author": "Author", "subject": "Subject", "tag": "Section", "publisher": "Publisher", "collection": "Collection",
             "year_from": "From", "year_to": "To", "binding": "Binding", "rarity": "Rarity", "in_stock": "In stock", "isbn": "ISBN"}
    param_of = {"text": "q", "in_stock": "in_stock"}
    active = [{"label": names[k], "value": "yes" if v is True else str(v), "url": _link(params, **{param_of.get(k, k): None})}
              for k, v in filters.items() if k in names]
    title = f"Search: {filters['text']}" if filters.get("text") else "Books"
    return render(request, "storefront/books.html", {
        "found": found, "groups": [(name, items) for name, items in groups if items], "active": active, "params": params,
        "title": title, "pager": _pages(params, found["page"], found["pages"]), "sorts": public.PUBLIC_SORTS,
        "in_stock_url": _link(params, in_stock=None if filters.get("in_stock") else "1"),
        "rare_url": _link(params, rarity=None if filters.get("rarity") else "rare"),
        "hidden": [(k, v) for k, v in params.items() if k not in ("sort", "order", "page")],
        "canonical": _absolute(reverse("storefront:books")) if not params else None,
    })


@require_safe
def book(request: HttpRequest, book_id: int, slug: str | None = None) -> HttpResponse:
    detail = public.book(book_id)
    if detail is None:
        raise Http404("no such book")
    path = reverse("storefront:book", args=[book_id, detail["slug"]])
    if slug != detail["slug"]:
        return HttpResponseRedirect(path, status=301)
    settings = current()
    canonical = _absolute(path)
    email = request.user.email if request.user.is_authenticated else ""
    return render(request, "storefront/book.html", {
        "book": detail, "related": public.related(book_id), "canonical": canonical, "email": email,
        "jsonld": public.jsonld(detail, canonical, settings.currency),
        "og_image": detail["cover"] if (detail["cover"] or "").startswith("https://") else _absolute("/static/brand/social.png"),
    })


@require_safe
def card_image(request: HttpRequest, book_id: int, scan_id: int) -> FileResponse:
    where = public.card_image(book_id, scan_id)
    if where is None:
        raise Http404("no such card")
    kind = {".png": "image/png", ".webp": "image/webp"}.get(where.suffix.lower(), "image/jpeg")
    response = FileResponse(where.open("rb"), content_type=kind)
    response["Cache-Control"] = "public, max-age=86400"
    return response


def _shelf(request: HttpRequest, kind: str, found: dict[str, Any] | None, slug: str | None) -> HttpResponse:
    if found is None:
        raise Http404(f"no such {kind}")
    path = reverse(f"storefront:{kind}", args=[found["id"], found["slug"]])
    if slug != found["slug"]:
        return HttpResponseRedirect(path, status=301)
    page = _page_number(request)
    pages = max(1, -(-found["total"] // public.PER_PAGE))
    return render(request, "storefront/shelf.html", {"kind": kind, "shelf": found, "canonical": _absolute(path),
                                                     "pager": _pages({}, page, pages)})


@require_safe
def author(request: HttpRequest, author_id: int, slug: str | None = None) -> HttpResponse:
    return _shelf(request, "author", public.author(author_id, _page_number(request)), slug)


@require_safe
def subject(request: HttpRequest, subject_id: int, slug: str | None = None) -> HttpResponse:
    return _shelf(request, "subject", public.subject(subject_id, _page_number(request)), slug)


@require_safe
def collection(request: HttpRequest, collection_id: int, slug: str | None = None) -> HttpResponse:
    return _shelf(request, "collection", public.collection(collection_id, _page_number(request)), slug)


@require_safe
def inside(request: HttpRequest) -> HttpResponse:
    q = (request.GET.get("q") or "").strip()[:public.QUERY_MAX]
    book_id = request.GET.get("book")
    book_id = int(book_id) if book_id and book_id.isdigit() and len(book_id) < 12 else None
    one = public.book(book_id) if book_id else None
    found = None
    if q:
        wait = limits.check("inside", request, INSIDE_LIMITS)
        if wait:
            return limited(request, wait)
        found = public.inside(q, book_id=one["id"] if one else None, page=_page_number(request, public.INSIDE_MAX_PAGE))
    totals = cache.get("storefront:inside-totals")
    if totals is None:
        totals = booktext.inside_totals()
        cache.set("storefront:inside-totals", totals, 600)
    params = {"q": q, **({"book": str(one["id"])} if one else {})}
    return render(request, "storefront/inside.html", {
        "q": q, "found": found, "one": one, "totals": totals, "limits": {"books": public.INSIDE_BOOKS_PER_PAGE,
                                                                          "snippets": public.SNIPPETS_PER_BOOK, "words": public.SNIPPET_WORDS},
        "pager": _pages(params, found["page"], found["pages"]) if found else None})


@require_http_methods(["GET", "HEAD", "POST"])
def ask(request: HttpRequest) -> HttpResponse:
    settings = current()
    month = asking.month_of()
    context: dict[str, Any] = {"max": asking.QUESTION_MAX, "per_hour": settings.ask_limit_hour, "per_day": settings.ask_limit_day,
                               "resting": asking.resting(settings, month), "reopens": asking.next_month(month), "question": ""}
    if request.method != "POST" or context["resting"]:
        return render(request, "storefront/ask.html", context)
    try:
        question = asking.clean(request.POST.get("question"))
    except asking.AskError as exc:
        context.update(error=str(exc), question=(request.POST.get("question") or "")[:asking.QUESTION_MAX])
        return render(request, "storefront/ask.html", context, status=422)
    context["question"] = question
    wait = limits.check("ask", request, [limits.Limit(settings.ask_limit_hour, 3600), limits.Limit(settings.ask_limit_day, 86400)])
    if wait:
        return limited(request, wait)
    try:
        result = asking.answer(settings, question)
    except AIUnavailable as exc:
        log.warning("ask unavailable", extra={"error": str(exc)})
        context["unavailable"] = True
        return render(request, "storefront/ask.html", context, status=503)
    cited = [public.listing(item) for item in result["books"]]
    context.update(answered=True, books=cited, answer=asking.cited_text(result["answer"], {b["id"]: b for b in cited}))
    return render(request, "storefront/ask.html", context)


# ---------------------------------------------------------------- the want list

@require_POST
def notify(request: HttpRequest, book_id: int) -> HttpResponse:
    detail = public.book(book_id)
    if detail is None:
        raise Http404("no such book")
    back = reverse("storefront:book", args=[book_id, detail["slug"]])
    wait = limits.check("want", request, WANT_LIMITS)
    if wait:
        return limited(request, wait)
    try:
        entry, confirm = wants.want(book_id, request.POST.get("email", ""), user=request.user)
    except wants.WantError as exc:
        messages.error(request, str(exc))
        return HttpResponseRedirect(back, status=303)
    if confirm:
        from . import tasks

        try:
            tasks.want_confirmation.delay(entry.id)
        except Exception:   # noqa: BLE001 - the entry stands; the visitor can ask again for the email
            log.exception("want confirmation not sent", extra={"want_id": entry.id})
        messages.success(request, "Check your email: the link in it puts you on the list for this book.")
    else:
        messages.success(request, "You are on the list. We will email you once when a copy comes in.")
    return HttpResponseRedirect(back, status=303)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def want_confirm(request: HttpRequest, token: str) -> HttpResponse:
    """GET asks, POST confirms: a mail scanner that follows links must not sign anyone up."""
    entry = WantedBook.objects.select_related("book").filter(token=token).first()
    if entry is None:
        raise Http404("no such entry")
    if request.method == "POST":
        wants.confirm(token)
        return render(request, "storefront/want.html", {"entry": entry, "done": "confirmed"})
    return render(request, "storefront/want.html", {"entry": entry, "ask": "confirm"})


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def want_stop(request: HttpRequest, token: str) -> HttpResponse:
    entry = WantedBook.objects.select_related("book").filter(token=token).first()
    if entry is None:
        return render(request, "storefront/want.html", {"done": "gone"})
    if request.method == "POST":
        wants.stop(token)
        return render(request, "storefront/want.html", {"entry": entry, "done": "stopped"})
    return render(request, "storefront/want.html", {"entry": entry, "ask": "stop"})


# ---------------------------------------------------------------- the cart and checkout

def _back(request: HttpRequest, fallback: str) -> str:
    target = request.POST.get("next") or ""
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return target
    return fallback


@never_cache
@require_safe
def cart(request: HttpRequest) -> HttpResponse:
    settings = current()
    found = carts.contents(request)
    for title in found["gone"]:
        messages.warning(request, f"{title} is no longer available, so it was taken out of your cart.")
    if request.GET.get("checkout") == "cancelled":
        messages.info(request, "Checkout was cancelled. Your books are still in your cart.")
    return render(request, "storefront/cart.html", {"cart": found, "countries": settings.ship_countries, "open": settings.checkout_open})


@require_POST
def cart_add(request: HttpRequest) -> HttpResponse:
    if not current().checkout_open:
        messages.info(request, "Checkout is not open yet.")
    else:
        messages.info(request, carts.add(request, request.POST.get("sku", "")))
    return HttpResponseRedirect(_back(request, reverse("storefront:cart")), status=303)


@require_POST
def cart_remove(request: HttpRequest) -> HttpResponse:
    carts.remove(request, request.POST.get("sku", ""))
    return HttpResponseRedirect(reverse("storefront:cart"), status=303)


@require_POST
def cart_country(request: HttpRequest) -> HttpResponse:
    if not carts.set_ship_to(request, request.POST.get("country", "")):
        messages.error(request, "The shop does not ship there.")
    return HttpResponseRedirect(reverse("storefront:cart"), status=303)


@never_cache
@require_POST
def begin_checkout(request: HttpRequest) -> HttpResponse:
    if not current().checkout_open:
        return render(request, "storefront/closed.html", status=503)
    try:
        url = checkout.begin(request)
    except checkout.CheckoutError as exc:
        messages.error(request, str(exc))
        return HttpResponseRedirect(reverse("storefront:cart"), status=303)
    return HttpResponseRedirect(url, status=303)


@never_cache
@require_safe
def checkout_success(request: HttpRequest) -> HttpResponse:
    session_id = request.GET.get("session_id", "")
    order = checkout.success(request, session_id) if SESSION_ID.match(session_id) else None
    if order is None:
        raise Http404("no such checkout")
    paid = order.status in (OrderStatus.PLACED, OrderStatus.FULFILLED)
    response = render(request, "storefront/success.html", {"order": order, "paid": paid, "waiting": order.status == OrderStatus.OPEN})
    response["Referrer-Policy"] = "no-referrer"
    return response


LABELS = {OrderStatus.OPEN: "Awaiting payment", OrderStatus.PLACED: "Paid; being packed", OrderStatus.FULFILLED: "Shipped",
          OrderStatus.CANCELLED: "Cancelled"}


def _label(order: Order) -> str:
    if order.status == OrderStatus.FULFILLED and order.fulfilment != "ship":
        return "Collected"
    return LABELS.get(order.status, order.status)


def _order_view(order: Order) -> dict[str, Any]:
    data = sales.order_dict(order)
    data["lines"] = [line for line in data["lines"] if line["active"] or line["returned_at"]]
    where = order.shipping_address or {}
    data["ship_to"] = ", ".join(x for x in (where.get("name"), where.get("city"), where.get("region"), where.get("country")) if x)
    data["label"] = _label(order)
    return data


@never_cache
@require_safe
def order_status(request: HttpRequest, token: str) -> HttpResponse:
    order = emails.order_from_token(token)
    if order is None:
        raise Http404("no such order")
    response = render(request, "storefront/order.html", {"order": _order_view(order)})
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex"
    return response


# ---------------------------------------------------------------- the customer's account

def own_orders(user):
    """The orders of a signed-in customer: those of their customer record, and those placed with one of
    their verified addresses. Checkouts that were never paid are left out."""
    from allauth.account.models import EmailAddress

    addresses = list(EmailAddress.objects.filter(user=user, verified=True).values_list("email", flat=True))
    match = Q(customer__user=user)
    for address in addresses:
        match |= Q(email__iexact=address)
    return (Order.objects.filter(match).exclude(status=OrderStatus.CANCELLED, payments__isnull=True)
            .exclude(status=OrderStatus.OPEN, payments__isnull=True).distinct().order_by("-id"))


@never_cache
@login_required
@require_safe
def account(request: HttpRequest) -> HttpResponse:
    from allauth.account.models import EmailAddress

    addresses = list(EmailAddress.objects.filter(user=request.user, verified=True).values_list("email", flat=True))
    wanted = list(WantedBook.objects.select_related("book").filter(Q(user=request.user) | Q(email__in=[a.lower() for a in addresses])))
    for entry in wanted:
        entry.book_slug = public.slug(entry.book.title)
    orders = [{"number": o.number, "placed_at": o.placed_at or o.created_at, "total_cents": o.total_cents, "label": _label(o),
               "url": reverse("storefront:order", args=[emails.order_token(o)])} for o in own_orders(request.user)[:100]]
    return render(request, "storefront/account.html", {"orders": orders, "wanted": wanted})


@login_required
@require_POST
def account_want_remove(request: HttpRequest, want_id: int) -> HttpResponse:
    from allauth.account.models import EmailAddress

    addresses = [a.lower() for a in EmailAddress.objects.filter(user=request.user, verified=True).values_list("email", flat=True)]
    WantedBook.objects.filter(Q(user=request.user) | Q(email__in=addresses), id=want_id).delete()
    return HttpResponseRedirect(reverse("storefront:account"), status=303)


# ---------------------------------------------------------------- Stripe

@csrf_exempt
@require_POST
def stripe_webhook(request: HttpRequest) -> HttpResponse:
    """Stripe's events, verified by their signature over the raw body, each applied once."""
    secret = current().stripe_webhook_secret
    if not secret:
        raise Http404("the web store is not set up")
    if len(request.body) > WEBHOOK_MAX_BYTES:
        return HttpResponse(status=413)
    try:
        stripe.Webhook.construct_event(request.body, request.headers.get("Stripe-Signature"), secret)
        event = json.loads(request.body)
    except (ValueError, stripe.SignatureVerificationError):
        log.warning("stripe webhook refused: bad signature or body")
        return HttpResponseBadRequest("bad signature")
    outcome = checkout.handle_event(event)
    log.info("stripe event", extra={"event_type": event.get("type"), "outcome": outcome})
    return JsonResponse({"received": True, "outcome": outcome})


# ---------------------------------------------------------------- robots, errors

@require_GET
def robots(request: HttpRequest) -> HttpResponse:
    closed = ["/staff/", "/admin/", "/api/", "/cart/", "/checkout/", "/account/", "/accounts/", "/orders/", "/wants/", "/webhooks/",
              "/search/", "/library/inside/", "/ask/"]
    lines = ["User-agent: *", *[f"Disallow: {path}" for path in closed], "", f"Sitemap: {_absolute('/sitemap.xml')}", ""]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


def not_found(request: HttpRequest, exception: Exception | None = None) -> HttpResponse:
    if request.path.startswith("/api/"):
        return error_response(404, "resource.not_found", "not found")
    return render(request, "404.html", status=404)


def server_error(request: HttpRequest) -> HttpResponse:
    """No database, no session: whatever broke may be either."""
    if request.path.startswith("/api/"):
        return error_response(500, "internal.error", "something went wrong; the log has the details")
    return HttpResponse(loader.get_template("500.html").render({"SHOP_NAME": NAME}), status=500)


def csrf_failure(request: HttpRequest, reason: str = "") -> HttpResponse:
    return render(request, "storefront/csrf.html", status=403)
