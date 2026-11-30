from decimal import Decimal

import pytest

from apps.catalog.models import CatalogExternalId, Color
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


def test_brickowl_colours_map_through_bl_ids(bo_channel, stock):
    from apps.catalog.models import ColorExternalId

    session = FakeSession().add("GET", r"/catalog/color_list$", {
        "38": {"id": "38", "name": "Black", "bl_ids": ["11"], "ldraw_ids": ["0"]},
        "999": {"id": "999", "name": "Unknown here", "bl_ids": ["4242"]},
    })
    assert BrickOwlAdapter(bo_channel, session=session).sync_colors() == 1
    assert ColorExternalId.objects.get(marketplace="brickowl").color_id == 11


def test_brickowl_lookup_stores_boid_without_colour(bo_channel, stock):
    session = FakeSession().add("GET", r"/catalog/id_lookup$", {"boids": ["771344"]})
    assert BrickOwlAdapter(bo_channel, session=session).lookup_boid(stock["part"].item) == "771344"
    assert session.calls[0]["query"] | {"key": ""} == {"key": "", "id": "3001", "type": "Part", "id_type": "bl_item_no"}
    e = CatalogExternalId.objects.get(marketplace="brickowl")
    assert (e.item_id, e.color_id) == (stock["part"].item_id, None)


def test_brickowl_learns_boid_from_bricklink_id_in_row(bo_channel, stock):
    from apps.catalog.models import ColorExternalId

    ColorExternalId.objects.create(color=stock["part"].color, marketplace="brickowl", external_id="38")
    session = FakeSession().add("GET", r"/inventory/list$", [
        {"lot_id": "9001", "boid": "771344", "type": "Part", "color_id": "38", "con": "usedg", "qty": "100",
         "price": "0.055", "ids": [{"id": "3001", "type": "design_id"}, {"id": "3001", "type": "bl_item_no"}]},
    ])
    [lot] = BrickOwlAdapter(bo_channel, session=session).fetch_inventory()
    assert (lot.item_type, lot.number, lot.color_id) == ("P", "3001", 11)
    assert CatalogExternalId.objects.filter(marketplace="brickowl", external_id="771344").exists()


def test_brickowl_order_uses_confirmed_fields(bo_channel, stock):
    session = (FakeSession()
               .add("GET", r"/order/list$", [{"order_id": "44", "order_date": "1764400000", "status_id": "2"}])
               .add("GET", r"/order/view$", {
                   "order_id": "44", "iso_order_time": "2026-11-29T10:00:00+00:00", "status": "Payment Received",
                   "status_id": "2", "base_currency": "EUR", "sub_total": "5.50", "ship_total": "4.00",
                   "base_order_total": "9.50", "brickowl_fee": "0.24", "customer_username": "owlfan",
                   "buyer_name": "Ann", "ship_first_name": "Ann", "ship_last_name": "Lee", "ship_country_code": "NL",
                   "ship_post_code": "1011", "ship_city": "Amsterdam", "ship_street_1": "Dam 1",
                   "ship_method_name": "PostNL"})
               .add("GET", r"/order/items$", []))
    [o] = BrickOwlAdapter(bo_channel, session=session).fetch_orders(None)
    assert (o.buyer_username, o.shipping_method, o.channel_fee, o.grand_total, o.status) == (
        "owlfan", "PostNL", Decimal("0.24"), Decimal("9.50"), "to_pick")
    assert o.paid_at == o.ordered_at


def test_brickowl_coloured_boid_maps_through_design_boid(bo_channel, stock):
    from apps.catalog.models import ColorExternalId

    CatalogExternalId.objects.create(item=stock["part"].item, color=None, marketplace="brickowl",
                                     external_id="771344")
    ColorExternalId.objects.create(color=stock["part"].color, marketplace="brickowl", external_id="38")
    session = FakeSession().add("GET", r"/inventory/list$", [
        {"lot_id": "9001", "boid": "771344-38", "type": "Part", "con": "usedg", "qty": "100", "price": "0.055"},
        {"lot_id": "9002", "boid": "771344-38", "type": "Part", "color_id": "38", "con": "new", "qty": "5",
         "price": "0.1"},
    ])
    lots = BrickOwlAdapter(bo_channel, session=session).fetch_inventory()
    assert [(l.item_type, l.number, l.color_id, l.condition) for l in lots] == [("P", "3001", 11, "U"),
                                                                                ("P", "3001", 11, "N")]


def test_woocommerce_reads_many_products_in_parallel_in_order(woo_channel):
    from apps.channels.models import ApiCall

    products = [{"id": n, "sku": f"S{n}-1"} for n in range(1, 151)]
    seen = []
    session = (FakeSession()
               .add("GET", r"/products$", lambda call: products[:100] if call["query"]["page"] == "1" else products[100:])
               .add("GET", r"/products/\d+/variations$", lambda call: [
                   {"id": 1000 + int(call["path"].split("/")[-2]), "sku": f"S{call['path'].split('/')[-2]}-1U0",
                    "stock_quantity": 1, "regular_price": "10"}]))
    adapter = WooCommerceAdapter(woo_channel, session=session)
    adapter.progress = lambda done, total: seen.append((done, total))
    lots = adapter.fetch_inventory()
    assert [l.number for l in lots] == [f"{n}-1" for n in range(1, 151)]
    assert seen == [(0, None), (100, 150), (150, 150)]
    assert ApiCall.objects.filter(service="woocommerce").count() == 2 + 150


def test_woocommerce_parallel_read_fails_cleanly_when_shop_is_down(woo_channel):
    import pytest as _pytest

    from apps.channels.http import ChannelUnavailable

    session = (FakeSession()
               .add("GET", r"/products$", [{"id": 1, "sku": "S1-1"}, {"id": 2, "sku": "S2-1"}])
               .add("GET", r"/products/\d+/variations$", {"code": "error"}, status=503))
    with _pytest.raises(ChannelUnavailable):
        WooCommerceAdapter(woo_channel, session=session).fetch_inventory()
    woo_channel.refresh_from_db()
    assert woo_channel.status == "down"


def test_woocommerce_asks_only_for_needed_fields(woo_channel):
    session = (FakeSession()
               .add("GET", r"/products$", [{"id": 10, "sku": "S75367-1"}])
               .add("GET", r"/products/10/variations$", []))
    WooCommerceAdapter(woo_channel, session=session).fetch_inventory()
    assert session.calls[0]["query"]["_fields"] == "id,sku"
    assert session.calls[1]["query"]["_fields"] == "id,sku,stock_quantity,regular_price,price,attributes"


def test_woocommerce_colour_comes_from_the_colour_name_not_the_sku_number(woo_channel, stock):
    Color.objects.create(id=150, name="Medium Nougat")
    Color.objects.create(id=86, name="Light Bluish Gray")
    colour = lambda name: [{"id": 4, "name": "Color", "slug": "pa_color", "option": name},
                           {"id": 5, "name": "Condition", "slug": "pa_condition", "option": "New"}]
    session = (FakeSession()
               .add("GET", r"/products$", [{"id": 10, "sku": "P2821"}, {"id": 20, "sku": "S75367-1"}])
               .add("GET", r"/products/10/variations$", [
                   {"id": 11, "sku": "P2821N51", "stock_quantity": 40, "price": "0.10", "attributes": colour("Medium Nougat")},
                   {"id": 12, "sku": "P2821N34", "stock_quantity": 5, "price": "0.10", "attributes": colour("Light Bluish Grey")},
                   {"id": 13, "sku": "P2821N8", "stock_quantity": 3, "price": "0.10", "attributes": colour("Unknown Pink")}])
               .add("GET", r"/products/20/variations$", [
                   {"id": 21, "sku": "S75367-1U0", "stock_quantity": 3, "price": "549.99", "attributes": []}]))
    lots = {l.sku: l for l in WooCommerceAdapter(woo_channel, session=session).fetch_inventory()}
    assert (lots["P2821N51"].item_type, lots["P2821N51"].number, lots["P2821N51"].color_id) == ("P", "2821", 150)
    assert lots["P2821N34"].color_id == 86  # grey/gray and case don't matter
    assert lots["P2821N8"].item_type is None  # a colour we don't know is reported, never guessed from the number
    assert lots["S75367-1U0"].color_id == 0  # no colour name: the number is used


def test_woocommerce_order_line_colour_comes_from_meta_data(woo_channel, stock):
    Color.objects.create(id=150, name="Medium Nougat")
    order = {"id": 1, "number": "1", "status": "processing", "currency": "EUR", "total": "4.00",
             "line_items": [{"product_id": 10, "variation_id": 11, "sku": "P2821N51", "quantity": 40, "total": "4.00",
                             "total_tax": "0", "meta_data": [{"key": "pa_color", "value": "medium-nougat",
                                                              "display_key": "Color", "display_value": "Medium Nougat"}]}]}
    [o] = WooCommerceAdapter(woo_channel, session=FakeSession().add("GET", r"/orders$", [order])).fetch_orders(None)
    assert (o.lines[0].item_type, o.lines[0].number, o.lines[0].color_id, o.lines[0].condition) == ("P", "2821", 150, "N")


def test_woocommerce_wrong_old_link_is_replaced_by_the_right_lot(woo_channel, stock):
    from apps.channels.models import Listing
    from apps.channels.shadow import compare_inventory

    # Linked earlier to the wrong lot (the part), e.g. when colours were still read from the SKU number.
    Listing.objects.create(lot=stock["part"], channel=woo_channel, external_id="10:11")
    session = (FakeSession()
               .add("GET", r"/products$", [{"id": 10, "sku": "S75367-1"}])
               .add("GET", r"/products/10/variations$", [
                   {"id": 11, "sku": "S75367-1U0", "stock_quantity": 3, "price": "549.99", "attributes": []}]))
    report = compare_inventory(woo_channel, WooCommerceAdapter(woo_channel, session=session))
    assert report.matched_by == {"key": 1}
    assert Listing.objects.get(channel=woo_channel, lot=stock["set"]).external_id == "10:11"
    assert Listing.objects.get(channel=woo_channel, lot=stock["part"]).external_id == ""


def test_every_call_says_it_comes_from_besync(bo_channel, woo_channel, stock):
    session = FakeSession().add("GET", r"/inventory/list$", [])
    BrickOwlAdapter(bo_channel, session=session).fetch_inventory()
    session2 = FakeSession().add("GET", r"/products$", [])
    WooCommerceAdapter(woo_channel, session=session2).fetch_inventory()
    for call in session.calls + session2.calls:
        assert call["headers"]["User-Agent"].startswith("BeSync/")


def test_brickowl_plain_new_set_matches_our_sealed_set(bo_channel, stock):
    from apps.channels.matching import LotMatcher

    lot = stock["set"]
    lot.condition, lot.completeness = "N", "S"
    lot.save()
    m = LotMatcher(bo_channel)
    # BrickOwl "new" carries no sealed/complete; our only new 75367-1 lot is sealed.
    assert m.match("", "S", "75367-1", 0, "N", "") == (lot.id, "key")
    # Two of our lots that only differ in completeness: don't guess.
    lot.pk, lot.completeness = None, "C"
    lot.save()
    assert LotMatcher(bo_channel).match("", "S", "75367-1", 0, "N", "")[1] == "ambiguous"


def test_brickowl_keeps_every_boid_of_a_bricklink_number(bo_channel, stock):
    session = FakeSession().add("GET", r"/catalog/id_lookup$", {"boids": ["111", "222"]})
    adapter = BrickOwlAdapter(bo_channel, session=session)
    assert adapter.lookup_boid(stock["set"].item) == "111"
    assert set(CatalogExternalId.objects.filter(item=stock["set"].item).values_list("external_id", flat=True)) == {
        "111", "222"}
    assert adapter._map("222", None)[:2] == ("S", "75367-1")


def test_brickowl_unknown_boid_is_paired_with_our_lot(bo_channel, stock):
    from apps.catalog.models import ColorExternalId

    ColorExternalId.objects.create(color=stock["part"].color, marketplace="brickowl", external_id="38")
    session = FakeSession().add("GET", r"/inventory/list$", [
        # our set: 3 units at 499.99 (no markup rule in this test)
        {"lot_id": "1", "boid": "555", "con": "usedc", "qty": "3", "price": "499.99"},
        # our part 3001 black: 100 units at 0.05, coloured BOID
        {"lot_id": "2", "boid": "771344-38", "con": "usedg", "qty": "100", "price": "0.050"},
        # nothing of ours fits this one
        {"lot_id": "3", "boid": "999", "con": "new", "qty": "7", "price": "1.00"},
    ])
    adapter = BrickOwlAdapter(bo_channel, session=session)
    unknown = [r for r in adapter.fetch_inventory() if r.item_type is None]
    paired, unpaired = adapter.pair_unknown(unknown)
    assert paired == 2 and [r.remote_item_id for r in unpaired] == ["999"]
    assert adapter._map("555", None)[:2] == ("S", "75367-1")
    assert adapter._map("771344-38", None) == ("P", "3001", 11)
