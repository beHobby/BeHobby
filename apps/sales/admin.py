from django.contrib import admin, messages
from django.template.response import TemplateResponse
from django.utils import timezone

from . import picking
from .models import Customer, OrderLine, SalesOrder, Shipment


class OrderLineInline(admin.TabularInline):
    model = OrderLine
    raw_id_fields = ["lot"]
    extra = 0


class ShipmentInline(admin.TabularInline):
    model = Shipment
    fields = ["carrier", "service", "tracking_number", "weight_g", "shipped_at"]
    extra = 0


@admin.register(SalesOrder)
class SalesOrderAdmin(admin.ModelAdmin):
    list_display = ["number", "channel", "channel_order_ref", "customer", "ordered_at", "status", "currency",
                    "grand_total", "risk_flags"]
    list_filter = ["channel", "status", "currency"]
    search_fields = ["channel_order_ref", "customer__name", "customer__email"]
    inlines = [OrderLineInline, ShipmentInline]
    raw_id_fields = ["customer", "shipping_address", "billing_address", "pickup_point_address"]
    actions = ["print_pick_list", "print_packing_lists", "mark_packed", "mark_shipped"]

    @admin.action(description="Print pick list (all selected orders, sorted by bin)")
    def print_pick_list(self, request, queryset):
        orders = picking.orders_for(queryset.values_list("pk", flat=True))
        lines = picking.pick_list(orders)
        return TemplateResponse(request, "sales/pick_list.html", {
            "orders": orders, "lines": lines, "total_qty": sum(l.quantity for l in lines), "now": timezone.now()})

    @admin.action(description="Print packing lists (one page per order)")
    def print_packing_lists(self, request, queryset):
        orders = picking.orders_for(queryset.values_list("pk", flat=True))
        return TemplateResponse(request, "sales/packing_list.html", {"pages": picking.packing_lists(orders)})

    @admin.action(description="Mark as packed")
    def mark_packed(self, request, queryset):
        n = picking.mark_packed(queryset)
        skipped = queryset.count() - n
        self.message_user(request, f"{n} order(s) marked packed." + (
            f" {skipped} skipped (not 'to pick')." if skipped else ""), messages.SUCCESS if n else messages.WARNING)

    @admin.action(description="Mark as shipped (add tracking on the order afterwards)")
    def mark_shipped(self, request, queryset):
        n = picking.mark_shipped(queryset)
        skipped = queryset.count() - n
        self.message_user(request, f"{n} order(s) marked shipped." + (
            f" {skipped} skipped (not 'to pick' or 'packed')." if skipped else ""),
            messages.SUCCESS if n else messages.WARNING)


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ["name", "email", "company_name"]
    search_fields = ["name", "email"]
