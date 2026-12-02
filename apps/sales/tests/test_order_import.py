from datetime import date
from decimal import Decimal

import pytest

from apps.channels.adapters.bricklink import BrickLinkAdapter
from apps.channels.adapters.woocommerce import WooCommerceAdapter
from apps.channels.http import ChannelUnavailable
from apps.channels.models import Channel, Listing
from apps.channels.tests.fakes import FakeSession, timeout
from apps.core.fx import parse_ecb
from apps.core.models import FxRate
from apps.inventory.models import StockMovement
from apps.sales.models import OrderLineCost, SalesOrder
from apps.sales.order_import import import_orders


def bl_orders(status="PAID"):
    return (FakeSession()
            .add("GET", r"/orders$", {"meta": {"code": 200}, "data": [
                {"order_id": 777, "date_ordered": "2026-11-20T10:00:00.000Z",
                 "date_status_changed": "2026-11-20T11:00:00.000Z"}]})
            .add("GET", r"/orders/777$", {"meta": {"code": 200}, "data": {
                "order_id": 777, "date_ordered": "2026-11-20T10:00:00.000Z", "status": status,
                "buyer_name": "brickfan", "buyer_email": "fan@example.org",
                "payment": {"method": "PayPal", "date_paid": "2026-11-20T10:30:00.000Z"},
                "shipping": {"method": "Mondial Relay", "address": {
                    "name": {"full": "Jan Peeters"}, "address1": "Kerkstraat 1", "city": "Gent",
                    "postal_code": "9000", "country_code": "BE"}},
                "cost": {"currency_code": "EUR", "subtotal": "1.5000", "shipping": "4.0000",
                         "grand_total": "5.5000"}}})
            .add("GET", r"/orders/777/items$", {"meta": {"code": 200}, "data": [[
                {"inventory_id": 502, "item": {"no": "3001", "type": "PART", "name": "Brick 2 x 4"},
                 "color_id": 11, "quantity": 30, "new_or_used": "U", "unit_price_final": "0.0500"}]]}))


def test_shadow_import_records_order_without_touching_stock(bl_channel, stock):
    result = import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders()))
    assert result.created == 1
    order = SalesOrder.objects.get()
    assert (order.channel_order_ref, order.status, order.currency, order.grand_total) == (
        "777", "to_pick", "EUR", Decimal("5.5"))
    assert order.customer.channel_usernames == {"bricklink": "brickfan"}
    assert order.shipping_address.country_id == "BE"
    assert order.lines.get().lot == stock["part"]  # matched by item, colour, condition
    assert stock["part"].quantity == 100
    assert not StockMovement.objects.filter(kind="sale").exists()
    bl_channel.refresh_from_db()
    assert bl_channel.order_cursor


def test_reimport_is_idempotent(bl_channel, stock):
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders()))
    bl_channel.order_cursor = ""
    result = import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders()))
    assert result.created == 0 and result.unchanged == 1 and SalesOrder.objects.count() == 1


def test_live_import_takes_fifo_stock_and_cancel_puts_it_back(bl_channel, stock):
    bl_channel.mode = Channel.Mode.LIVE
    bl_channel.save()
    Listing.objects.create(lot=stock["part"], channel=bl_channel, external_id="502")
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders()))
    assert stock["part"].quantity == 70
    cost = OrderLineCost.objects.get()
    assert (cost.quantity, cost.unit_cost) == (30, Decimal("0.0200"))

    bl_channel.order_cursor = ""
    result = import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders(status="CANCELLED")))
    assert result.stock_returned_orders == 1
    assert stock["part"].quantity == 100
    assert SalesOrder.objects.get().status == "cancelled"


def test_platform_down_keeps_cursor(bl_channel, stock):
    bl_channel.order_cursor = "2026-11-01T00:00:00+00:00"
    bl_channel.save()
    with pytest.raises(ChannelUnavailable):
        import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
            "GET", r"/orders$", raises=timeout())))
    bl_channel.refresh_from_db()
    assert bl_channel.order_cursor == "2026-11-01T00:00:00+00:00"


WOO_ORDER = {
    "id": 5001, "number": "5001", "status": "processing", "currency": "USD",
    "date_created_gmt": "2026-11-21T09:00:00", "date_paid_gmt": "2026-11-21T09:05:00",
    "total": "60.00", "total_tax": "0.00", "shipping_total": "10.00", "shipping_tax": "0.00",
    "discount_total": "0.00", "discount_tax": "0.00", "payment_method_title": "PayPal",
    "billing": {"first_name": "Ann", "last_name": "Lee", "email": "ann@example.org", "address_1": "1 Main St",
                "city": "Boston", "postcode": "02101", "country": "US"},
    "shipping": {}, "shipping_lines": [{"method_title": "bpost World"}],
    "line_items": [{"product_id": 10, "variation_id": 11, "sku": "S75367-1U0", "name": "Venator",
                    "quantity": 1, "total": "50.00", "total_tax": "0.00"}],
}


@pytest.fixture
def woo_channel(db):
    return Channel.objects.create(name="behobby.com", kind=Channel.Kind.WOOCOMMERCE, credentials_ref="WOOCOMMERCE",
                                  base_url="https://shop.example")


def test_foreign_currency_order_gets_ecb_rate_of_payment_day(woo_channel, stock):
    FxRate.objects.create(date=date(2026, 11, 20), currency="USD", rate_to_eur=Decimal("0.92000000"))
    import_orders(woo_channel, WooCommerceAdapter(woo_channel, session=FakeSession().add(
        "GET", r"/orders$", [WOO_ORDER])))
    order = SalesOrder.objects.get()
    assert order.currency == "USD" and order.grand_total == Decimal("60")
    assert order.fx_rate == Decimal("0.92")  # Friday's rate used, last published before payment
    assert order.risk_flags == []
    assert order.lines.get().lot == stock["set"]  # Woo SKU has no completeness: single used 75367-1 lot


def test_missing_rate_is_flagged_then_filled(woo_channel, stock):
    session = FakeSession().add("GET", r"/orders$", [WOO_ORDER])
    import_orders(woo_channel, WooCommerceAdapter(woo_channel, session=session))
    assert SalesOrder.objects.get().risk_flags == ["fx_rate_missing"]
    FxRate.objects.create(date=date(2026, 11, 21), currency="USD", rate_to_eur=Decimal("0.93"))
    import_orders(woo_channel, WooCommerceAdapter(woo_channel, session=session))
    order = SalesOrder.objects.get()
    assert order.risk_flags == [] and order.fx_rate == Decimal("0.93")


def test_parse_ecb_inverts_rates():
    xml = """<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
        xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref"><Cube><Cube time="2026-11-27">
        <Cube currency="USD" rate="1.0800"/><Cube currency="GBP" rate="0.8500"/></Cube></Cube></gesmes:Envelope>"""
    rows = parse_ecb(xml)
    assert rows[0] == (date(2026, 11, 27), "USD", Decimal("0.92592593"))
    assert rows[1][1] == "GBP"


def _woo(woo_channel, **changes):
    import_orders(woo_channel, WooCommerceAdapter(woo_channel, session=FakeSession().add(
        "GET", r"/orders$", [{**WOO_ORDER, **changes}])))
    return SalesOrder.objects.get()


def test_paid_pre_order_is_to_pick_and_on_hold(woo_channel, stock):
    order = _woo(woo_channel, status="pre-ordered", date_paid_gmt="2026-11-21T10:00:00")
    assert order.status == "to_pick" and order.hold_reason == "Pre-order"


def test_paid_order_with_unknown_status_counts_as_paid(woo_channel, stock):
    order = _woo(woo_channel, status="pending", date_paid_gmt=None)
    assert order.status == "awaiting_payment"
    order = _woo(woo_channel, status="pre-ordered", date_paid_gmt="2026-11-21T10:00:00")
    assert order.status == "to_pick" and order.hold_reason == "Pre-order"  # became a paid pre-order
    order = _woo(woo_channel, status="some-plugin-status", date_paid_gmt="2026-11-21T10:00:00")
    assert order.status == "to_pick"


def test_import_never_moves_an_order_back(woo_channel, stock):
    order = _woo(woo_channel, status="processing", date_paid_gmt="2026-11-21T10:00:00")
    SalesOrder.objects.filter(pk=order.pk).update(status="packed")
    assert _woo(woo_channel, status="processing", date_paid_gmt="2026-11-21T10:00:00").status == "packed"
    assert _woo(woo_channel, status="completed", date_paid_gmt="2026-11-21T10:00:00").status == "completed"
    assert _woo(woo_channel, status="cancelled", date_paid_gmt="2026-11-21T10:00:00").status == "cancelled"
