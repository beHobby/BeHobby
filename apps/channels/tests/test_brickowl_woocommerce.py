from decimal import Decimal

import pytest

from apps.catalog.models import CatalogExternalId
from apps.channels.adapters.brickowl import BrickOwlAdapter, bo_condition
from apps.channels.adapters.woocommerce import WooCommerceAdapter, parse_variation_sku
from apps.channels.models import Channel

from .fakes import FakeSession


@pytest.fixture
def bo_channel(db):
    return Channel.objects.create(name="BrickOwl", kind=Channel.Kind.BRICKOWL, credentials_ref="BRICKOWL")


@pytest.fixture
def woo_channel(db):
    return Channel.objects.create(name="behobby.com", kind=Channel.Kind.WOOCOMMERCE, credentials_ref="WOOCOMMERCE",
                                  base_url="https://shop.example")


def test_brickowl_maps_boids_to_bricklink_numbers(bo_channel, stock):
    CatalogExternalId.objects.create(item=stock["part"].item, color=stock["part"].color, marketplace="brickowl",
                                     external_id="771344-38")
    session = FakeSession().add("GET", r"/inventory/list$", [
        {"lot_id": "9001", "boid": "771344-38", "con": "usedg", "qty": "100", "price": "0.050"},
        {"lot_id": "9002", "boid": "999999", "con": "new", "qty": "1", "price": "1.000"},
    ])
    lots = BrickOwlAdapter(bo_channel, session=session).fetch_inventory()
    assert (lots[0].item_type, lots[0].number, lots[0].color_id, lots[0].condition, lots[0].quantity) == (
        "P", "3001", 11, "U", 100)
    assert lots[1].item_type is None  # unmapped BOID is reported, not dropped
    assert session.calls[0]["query"]["key"] == "bokey"


def test_brickowl_push_uses_absolute_quantity(bo_channel, stock):
    session = FakeSession().add("POST", r"/inventory/update$", {"status": "ok"})
    BrickOwlAdapter(bo_channel, session=session).push(stock["part"], "9001", 42, Decimal("0.05"))
    assert session.calls[0]["data"] == {"key": "bokey", "lot_id": "9001", "absolute_quantity": 42, "price": "0.050"}


def test_brickowl_conditions():
    assert bo_condition("N", "S") == "news"
    assert bo_condition("U", "C") == "usedc"
    assert bo_condition("U", "") == "usedg"


def test_variation_sku_parsing():
    assert parse_variation_sku("S75367-1", "S75367-1N0") == ("S", "75367-1", "N", 0)
    assert parse_variation_sku("P4972pb02", "P4972pb02N106") == ("P", "4972pb02", "N", 106)
    assert parse_variation_sku("S75367-1", "something-else") is None


def test_woocommerce_inventory_reads_variations(woo_channel):
    session = (FakeSession()
               .add("GET", r"/products$", [{"id": 10, "sku": "S75367-1"}])
               .add("GET", r"/products/10/variations$", [
                   {"id": 11, "sku": "S75367-1U0", "stock_quantity": 3, "regular_price": "549.99"}]))
    [lot] = WooCommerceAdapter(woo_channel, session=session).fetch_inventory()
    assert (lot.external_id, lot.item_type, lot.number, lot.condition, lot.color_id, lot.quantity, lot.price) == (
        "10:11", "S", "75367-1", "U", 0, 3, Decimal("549.99"))
    assert session.calls[0]["auth"] == ("wck", "wcs")


def test_brickowl_create_sends_brickowl_colour_for_parts(bo_channel, stock):
    from apps.catalog.models import ColorExternalId

    CatalogExternalId.objects.create(item=stock["part"].item, color=stock["part"].color, marketplace="brickowl",
                                     external_id="771344-38")
    ColorExternalId.objects.create(color=stock["part"].color, marketplace="brickowl", external_id="38")
    session = FakeSession().add("POST", r"/inventory/create$", {"lot_id": "9100"})
    assert BrickOwlAdapter(bo_channel, session=session).push(stock["part"], "", 5, Decimal("0.05")) == "9100"
    assert session.calls[0]["data"]["color_id"] == "38"


def test_probe_shape_hides_values():
    from apps.channels.management.commands.probe_channel import shape

    assert shape({"name": "Jan", "items": [{"price": "1.0", "qty": 2}]}) == {
        "items": [{"price": "str", "qty": "int"}, "(1 items)"], "name": "str"}


def test_brickowl_order_list_asks_for_all_orders_changed_since_last_run(bo_channel):
    from datetime import datetime, timezone

    session = FakeSession().add("GET", r"/order/list$", [])
    BrickOwlAdapter(bo_channel, session=session).fetch_orders(datetime(2026, 11, 29, tzinfo=timezone.utc))
    q = session.calls[0]["query"]
    assert (q["limit"], q["sort_by"], q["update_time"]) == ("5000", "updated", "1795910400")
