from django.contrib import admin

from .models import ApiCall, Channel, Listing, SyncOutbox


@admin.register(Channel)
class ChannelAdmin(admin.ModelAdmin):
    list_display = ["name", "kind", "mode", "status", "last_ok_at", "daily_call_budget"]
    readonly_fields = ["status", "last_ok_at", "last_error", "order_cursor"]


@admin.register(Listing)
class ListingAdmin(admin.ModelAdmin):
    list_display = ["lot", "channel", "external_id", "pushed_quantity", "pushed_price", "pushed_at"]
    list_filter = ["channel"]
    search_fields = ["external_id", "lot__item__number"]
    raw_id_fields = ["lot"]


@admin.register(SyncOutbox)
class SyncOutboxAdmin(admin.ModelAdmin):
    list_display = ["listing", "quantity", "price", "status", "attempts", "next_attempt_at"]
    list_filter = ["status", "listing__channel"]
    raw_id_fields = ["listing"]


@admin.register(ApiCall)
class ApiCallAdmin(admin.ModelAdmin):
    list_display = ["at", "service", "method", "endpoint", "status_code", "duration_ms"]
    list_filter = ["service", "status_code"]
