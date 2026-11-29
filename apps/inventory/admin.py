from django.contrib import admin

from .models import Location, Lot, StockBatch, StockMovement


class StockBatchInline(admin.TabularInline):
    model = StockBatch
    extra = 0
    fields = ("received_at", "quantity_received", "quantity_remaining", "unit_cost", "purchase_line")
    readonly_fields = fields


@admin.register(Lot)
class LotAdmin(admin.ModelAdmin):
    list_display = ("item", "color", "condition", "completeness", "price", "managed_by", "status")
    list_filter = ("item__item_type", "condition", "managed_by", "status")
    search_fields = ("item__number", "item__name")
    inlines = [StockBatchInline]
    raw_id_fields = ("item",)


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("at", "lot", "kind", "quantity", "unit_cost", "reference")
    list_filter = ("kind",)
    raw_id_fields = ("lot", "batch")


admin.site.register(Location)
