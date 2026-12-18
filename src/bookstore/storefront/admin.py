"""The web store in the back office: shipping rates are set here; Stripe events, Ask's spending and the want
list are there to read."""

from django.contrib import admin

from .models import AskUsage, ShippingRate, StripeEvent, WantedBook


@admin.register(ShippingRate)
class ShippingRateAdmin(admin.ModelAdmin):
    list_display = ("name", "base_cents", "per_item_cents", "min_days", "max_days", "countries", "active", "position")
    list_editable = ("active", "position")
    list_filter = ("active",)


class ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(StripeEvent)
class StripeEventAdmin(ReadOnly):
    list_display = ("received_at", "type", "outcome", "order", "reference", "amount_cents")
    list_filter = ("type", "outcome")
    search_fields = ("event_id", "reference", "order__number")
    readonly_fields = [f.name for f in StripeEvent._meta.fields]


@admin.register(AskUsage)
class AskUsageAdmin(ReadOnly):
    list_display = ("month", "requests", "tokens_in", "tokens_out", "cost_cents")
    readonly_fields = [f.name for f in AskUsage._meta.fields]


@admin.register(WantedBook)
class WantedBookAdmin(admin.ModelAdmin):
    list_display = ("book", "email", "confirmed_at", "notified_at", "created_at")
    list_filter = ("confirmed_at", "notified_at")
    search_fields = ("email", "book__title")
    raw_id_fields = ("book", "user")
    readonly_fields = ("token", "created_at")
