from datetime import datetime, timezone
from decimal import Decimal

import pytest
from django.contrib.auth.models import User

from apps.core.models import Country
from apps.inventory.models import Location, LotLocation
from apps.sales import picking
from apps.sales.models import Address, OrderLine, SalesOrder, Shipment


@pytest.fixture
def orders(bl_channel, stock):
    be = Country.objects.get_or_create(code="BE", defaults={"name": "Belgium", "is_eu": True})[0]
    LotLocation.objects.create(lot=stock["part"], location=Location.objects.create(code="A01", sort_order=1))
    LotLocation.objects.create(lot=stock["set"], location=Location.objects.create(code="Z99", sort_order=9))
    out = []
    for n, (part_qty, with_set) in enumerate([(30, True), (5, False)], start=1001):
        addr = Address.objects.create(name=f"Buyer {n}", line1="Kerkstraat 1", postal_code="9000", city="Gent",
                                      country=be)
        o = SalesOrder.objects.create(number=n, channel=bl_channel, channel_order_ref=str(n), shipping_address=addr,
                                      ordered_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
                                      status=SalesOrder.Status.TO_PICK)
        if with_set:
            OrderLine.objects.create(order=o, lot=stock["set"], quantity=1, unit_price=Decimal("499.99"))
        OrderLine.objects.create(order=o, lot=stock["part"], quantity=part_qty, unit_price=Decimal("0.05"))
        out.append(o)
    OrderLine.objects.create(order=out[1], description="Gift wrapping", quantity=1, unit_price=Decimal("0"))
    return out


def test_pick_list_merges_lots_across_orders_and_walks_bins_in_order(orders):
    lines = picking.pick_list(picking.orders_for([o.pk for o in orders]))
    assert [(l.bins, l.item, l.quantity) for l in lines] == [("A01", "3001", 35), ("Z99", "75367-1", 1),
                                                             ("?", "", 1)]
    assert lines[0].orders == [("1001", 30), ("1002", 5)]  # no platform number: our own
    assert lines[0].color == "Black" and lines[0].condition == "Used"
    assert lines[0].image == "https://img.bricklink.com/ItemImage/PN/11/3001.png"
    assert lines[1].image == "https://img.bricklink.com/ItemImage/SN/0/75367-1.png"


def test_packing_lists_one_page_per_order(orders):
    pages = picking.packing_lists(picking.orders_for([o.pk for o in orders]))
    assert [(o.number, [l.item for l in lines], qty) for o, lines, qty in pages] == [
        (1001, ["3001", "75367-1"], 31), (1002, ["3001", ""], 6)]


def test_mark_packed_then_shipped(orders):
    first, second = orders
    second.status = SalesOrder.Status.AWAITING_PAYMENT
    second.save()
    assert picking.mark_packed(SalesOrder.objects.all()) == 1
    assert picking.mark_shipped(SalesOrder.objects.all(), tracking_number="3S123") == 1
    first.refresh_from_db(), second.refresh_from_db()
    assert (first.status, second.status) == ("shipped", "awaiting_payment")
    assert Shipment.objects.get().tracking_number == "3S123"


def test_admin_actions_render_printable_pages(client, orders):
    client.force_login(User.objects.create_superuser("yves", "y@example.org", "x"))
    url = "/admin/sales/salesorder/"
    ids = [str(o.pk) for o in orders]
    page = client.post(url, {"action": "print_pick_list", "_selected_action": ids})
    assert page.status_code == 200 and b"Pick list" in page.content and b"#1001 \xc3\x9730" in page.content
    page = client.post(url, {"action": "print_packing_lists", "_selected_action": ids})
    assert page.content.count(b'class="page"') == 2 and b"Buyer 1002" in page.content and b"Belgium" in page.content
    client.post(url, {"action": "mark_packed", "_selected_action": ids})
    assert set(SalesOrder.objects.values_list("status", flat=True)) == {"packed"}


def test_order_ref_prefers_the_marketplace_number(orders):
    o = orders[0]
    assert o.ref == str(o.number)
    o.channel_order_ref = "BL-29384756"
    assert o.ref == "BL-29384756"
