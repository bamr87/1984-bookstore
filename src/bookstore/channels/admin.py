"""The back office's view of the channels: read-mostly. Listings change through the channels' sync, never by
hand here, so their fields are read-only; a webhook delivery or a run is a record and cannot be edited."""

from django.contrib import admin

from .models import ChannelSync, Listing, WebhookEvent


class ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Listing)
class ListingAdmin(ReadOnly):
    list_display = ("id", "channel", "copy", "status", "price_cents", "external_id", "last_synced_at", "attempts")
    list_filter = ("channel", "status")
    search_fields = ("copy__sku", "external_id")
    readonly_fields = [f.name for f in Listing._meta.fields]
    list_select_related = ("copy",)


@admin.register(WebhookEvent)
class WebhookEventAdmin(ReadOnly):
    list_display = ("received_at", "provider", "topic", "event_id", "processed_at", "attempts", "error")
    list_filter = ("provider", "topic")
    search_fields = ("event_id",)
    readonly_fields = [f.name for f in WebhookEvent._meta.fields]
    date_hierarchy = "received_at"


@admin.register(ChannelSync)
class ChannelSyncAdmin(ReadOnly):
    list_display = ("started_at", "channel", "kind", "finished_at", "counts", "error")
    list_filter = ("channel", "kind")
    readonly_fields = [f.name for f in ChannelSync._meta.fields]
    date_hierarchy = "started_at"
