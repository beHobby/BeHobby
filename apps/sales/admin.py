from django.contrib import admin

from .models import Customer, OrderLine, SalesOrder


class OrderLineInline(admin.TabularInline):
    model = OrderLine
    raw_id_fields = ["lot"]
    extra = 0


@admin.register(SalesOrder)
class SalesOrderAdmin(admin.ModelAdmin):
    list_display = ["number", "channel", "channel_order_ref", "customer", "ordered_at", "status", "currency",
                    "grand_total", "risk_flags"]
    list_filter = ["channel", "status", "currency"]
    search_fields = ["channel_order_ref", "customer__name", "customer__email"]
    inlines = [OrderLineInline]
    raw_id_fields = ["customer", "shipping_address", "billing_address", "pickup_point_address"]


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ["name", "email", "company_name"]
    search_fields = ["name", "email"]
