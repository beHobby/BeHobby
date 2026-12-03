from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.inventory.models import StockSnapshot
from apps.inventory.snapshot import take
from apps.sales.models import OrderLine, SalesOrder


def test_snapshot_stock_and_sales_and_trends_page(client, django_user_model, stock, bl_channel):
    now = timezone.now()
    for n, status in ((1, "to_pick"), (2, "cancelled")):
        o = SalesOrder.objects.create(number=n, channel=bl_channel, channel_order_ref=str(n), ordered_at=now,
                                      status=status)
        OrderLine.objects.create(order=o, lot=stock["part"], quantity=3, unit_price=Decimal("2.50"))
    snap = take()
    assert snap.units > 0 and snap.lots > 0 and snap.items > 0 and snap.sell_value > 0 and snap.by_type
    assert (snap.orders, snap.units_sold, snap.revenue, snap.month_orders) == (1, 3, Decimal("7.50"), 1)
    assert snap.sales_by_channel[bl_channel.name] == {"orders": 1, "units": 3, "revenue": 7.5}
    assert take().pk == snap.pk  # one row per day, updated
    call_command("stock_snapshot")  # the night run writes yesterday
    assert StockSnapshot.objects.filter(day=timezone.localdate() - timedelta(days=1)).exists()

    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True))
    page = client.get(reverse("sales:status_trends"), {"period": "year"})
    html = page.content.decode()
    assert page.status_code == 200 and "Your stock and sales" in html and "Average sales per day" in html
    assert page.context["shop"]["orders"]["now"] == 1
