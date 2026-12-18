"""``/api/v1``: the sales channels. Any staff account can see them; syncing, retrying and entering a Biblio
order need a manager or the owner (``channels.change_listing``)."""

from __future__ import annotations

from django.urls import path
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.request import Request
from rest_framework.response import Response

from ..accounts.permissions import HasPerm
from ..catalog.api import valid
from ..conf import SALES_CHANNELS
from ..core.api import acting, cursor, limit, money, out, page
from ..core.errors import ApiError
from ..sales import services as sales
from . import services, tasks
from .models import ListingStatus

MANAGE = HasPerm.of("channels.change_listing")


class SyncIn(serializers.Serializer):
    purge = serializers.BooleanField(default=False, help_text="Biblio only: the file replaces the whole inventory there")


class AddressIn(serializers.Serializer):
    name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    line1 = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    line2 = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    city = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    region = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    postal_code = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
    country = serializers.CharField(max_length=60, required=False, allow_blank=True, default="")


class BiblioLineIn(serializers.Serializer):
    sku = serializers.CharField(max_length=40)
    price = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True,
                                  help_text="What the buyer paid for it, e.g. '12.50'; the copy's price when left out")


class BiblioOrderIn(serializers.Serializer):
    order_id = serializers.CharField(max_length=120, help_text="Biblio's order number, e.g. 1005-8000000-3000000")
    lines = serializers.ListField(child=BiblioLineIn(), min_length=1, max_length=100)
    shipping = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    tax = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True)
    paid = serializers.CharField(max_length=20, required=False, allow_null=True, allow_blank=True,
                                 help_text="What Biblio took; the order's total when left out")
    email = serializers.EmailField(required=False, allow_null=True, allow_blank=True)
    name = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    phone = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
    address = AddressIn(required=False, allow_null=True)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


def _channel(channel: str) -> str:
    if channel not in SALES_CHANNELS:
        raise ApiError(404, "resource.not_found", f"no channel {channel}")
    return channel


@extend_schema(tags=["channels"])
@api_view(["GET"])
def channels(request: Request) -> Response:
    """Each channel: whether it is on (and what it still needs), its last runs, its listings by status and
    its latest errors."""
    return Response({"items": out(services.status())})


@extend_schema(tags=["channels"])
@api_view(["GET"])
def listings(request: Request) -> Response:
    """Listings, oldest first; filter by ``channel`` and ``status``."""
    n = limit(request)
    status = request.query_params.get("status") or None
    if status and status not in ListingStatus.values:
        raise ApiError(422, "request.invalid", f"status must be one of: {', '.join(ListingStatus.values)}",
                       [{"field": "status", "code": "invalid", "message": status}])
    channel = request.query_params.get("channel") or None
    items = services.list_listings(channel=_channel(channel) if channel else None, status=status,
                                   after_id=cursor(request.query_params.get("cursor")), limit=n)
    return Response(page(items, n))


@extend_schema(tags=["channels"], request=SyncIn)
@api_view(["POST"])
@permission_classes([MANAGE])
def sync(request: Request, channel: str) -> Response:
    """Bring every listing on a channel in step now (Biblio: and send its file). It runs as a task."""
    services.require_enabled(_channel(channel))
    body = valid(SyncIn, request)
    acting(request)
    if channel == "biblio" and body["purge"]:
        tasks.upload_biblio.delay(purge=True)
    else:
        tasks.sync_all.delay(channel)
    return Response({"channel": channel, "status": "queued"}, status=202)


@extend_schema(tags=["channels"], request=None)
@api_view(["POST"])
@permission_classes([MANAGE])
def retry(request: Request, listing_id: str) -> Response:
    """Try one listing again now (after fixing what its error said)."""
    listing = services.get_listing(listing_id)
    services.require_enabled(listing.channel)
    acting(request)
    tasks.sync_copy.delay(listing.copy_id, [listing.channel])
    return Response(out(services.listing_dict(services.get_listing(listing.id))), status=202)


@extend_schema(tags=["channels"], request=BiblioOrderIn)
@api_view(["POST"])
@permission_classes([MANAGE])
def biblio_order(request: Request) -> Response:
    """Enter a Biblio order from Biblio's email. Entering the same order number again changes nothing."""
    body = valid(BiblioOrderIn, request)
    lines = [(line["sku"], money(line.get("price"), "price")) for line in body["lines"]]
    acting(request)
    order, made = services.enter_biblio_order(
        order_id=body["order_id"], lines=lines, shipping_cents=money(body.get("shipping"), "shipping") or 0,
        tax_cents=money(body.get("tax"), "tax") or 0, paid_cents=money(body.get("paid"), "paid"), email=body.get("email") or None,
        name=body["name"], phone=body["phone"], address=dict(body["address"]) if body.get("address") else None, note=body["note"])
    return Response(out(sales.order_dict(order)), status=201 if made else 200)


urlpatterns = [
    path("channels", channels, name="channels"),
    path("channels/biblio/orders", biblio_order, name="channel-biblio-orders"),
    path("channels/<str:channel>/sync", sync, name="channel-sync"),
    path("listings", listings, name="listings"),
    path("listings/<str:listing_id>/retry", retry, name="listing-retry"),
]
