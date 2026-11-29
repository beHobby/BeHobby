from django.contrib import admin

from .models import Purchase, Supplier, SupplierAlias


@admin.register(Purchase)
class PurchaseAdmin(admin.ModelAdmin):
    list_display = ("number", "description", "supplier", "status", "purchase_date", "is_correction", "archived_at")
    list_filter = ("status", "is_correction")
    search_fields = ("description", "supplier__name")


admin.site.register(Supplier)
admin.site.register(SupplierAlias)
