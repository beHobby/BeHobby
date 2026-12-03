from decimal import Decimal

import pytest

from apps.channels.adapters.bricklink import BrickLinkAdapter
from apps.channels.models import Channel, Listing, SyncOutbox
from apps.channels.outbox import process_outbox, queue_lot
from apps.channels.shadow import compare_inventory
from apps.core.models import JobRun
from apps.inventory.models import Lot
from apps.inventory.services import consume_fifo

from .fakes import FakeSession, timeout
from .test_bricklink import INVENTORY


@pytest.fixture
def compared(bl_channel, stock):
    session = FakeSession().add("GET", r"/inventories$", INVENTORY)
    return compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=session))


def test_shadow_compare_links_lots_and_lists_differences(compared, bl_channel, stock):
    r = compared
    assert r.remote_lots == 3 and r.matched == 2 and r.newly_linked == 2
    assert {l.lot_id: l.external_id for l in Listing.objects.filter(channel=bl_channel)} == {
        stock["set"].id: "501", stock["part"].id: "502"}
    # Part: we hold 100, BrickLink shows 90.
    assert [(d["external_id"], d["our_quantity"], d["remote_quantity"]) for d in r.quantity_differences] == [
        ("502", 100, 90)]
    assert [d["external_id"] for d in r.only_on_platform] == ["503"]
    assert r.only_in_our_stock == []
    job = JobRun.objects.get(name="shadow_compare:BrickLink")
    assert job.status == JobRun.Status.OK and job.summary["counts"]["quantity_differences"] == 1


def test_second_compare_matches_by_remembered_id(compared, bl_channel, stock):
    session = FakeSession().add("GET", r"/inventories$", INVENTORY)
    again = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=session))
    assert dict(again.matched_by) == {"external_id": 2} and again.newly_linked == 0


def test_shadow_mode_never_pushes(compared, bl_channel, stock):
    consume_fifo(stock["part"], 30)  # 70 left, BrickLink was last seen at 90
    rows = queue_lot(stock["part"], [bl_channel])
    assert [(r.quantity, r.price) for r in rows] == [(70, Decimal("0.0500"))]
    result = process_outbox(bl_channel, adapter=None)  # no adapter at all: proves nothing is sent
    assert result.skipped_shadow == 1 and result.sent == 0
    assert result.would_push[0]["quantity"] == 70
    assert SyncOutbox.objects.get().status == SyncOutbox.Status.SKIPPED_SHADOW


def test_lots_managed_by_bricqer_are_never_queued(compared, bl_channel, stock):
    stock["part"].managed_by = Lot.ManagedBy.BRICQER
    stock["part"].save()
    assert queue_lot(stock["part"], [bl_channel]) == []


def test_unchanged_lot_queues_nothing_and_newer_change_replaces_pending(compared, bl_channel, stock):
    assert queue_lot(stock["set"], [bl_channel]) == []  # BrickLink already shows 3 at 499.99
    consume_fifo(stock["part"], 10)
    queue_lot(stock["part"], [bl_channel])
    consume_fifo(stock["part"], 10)
    queue_lot(stock["part"], [bl_channel])
    assert list(SyncOutbox.objects.values_list("quantity", "status")) == [(80, "pending")]


def test_live_push_when_platform_down_keeps_row_for_later(compared, bl_channel, stock):
    bl_channel.mode = Channel.Mode.LIVE
    bl_channel.save()
    consume_fifo(stock["part"], 100)
    queue_lot(stock["part"], [bl_channel])
    down = FakeSession().add("DELETE", r"/inventories/502$", raises=timeout())
    result = process_outbox(bl_channel, BrickLinkAdapter(bl_channel, session=down))
    row = SyncOutbox.objects.get()
    assert result.postponed == 1 and row.status == SyncOutbox.Status.PENDING and row.next_attempt_at
    assert row.priority == 10  # stock to zero goes first

    row.next_attempt_at = None
    row.save()
    up = FakeSession().add("DELETE", r"/inventories/502$", {"meta": {"code": 204}, "data": None})
    result = process_outbox(bl_channel, BrickLinkAdapter(bl_channel, session=up))
    assert result.sent == 1
    listing = Listing.objects.get(lot=stock["part"], channel=bl_channel)
    assert listing.external_id == "" and listing.pushed_quantity == 0


def test_paused_channel_sends_nothing(compared, bl_channel, stock):
    bl_channel.mode = Channel.Mode.PAUSED
    bl_channel.save()
    consume_fifo(stock["part"], 5)
    queue_lot(stock["part"], [bl_channel])
    assert process_outbox(bl_channel, adapter=None).stopped_reason == "paused"
    assert SyncOutbox.objects.get().status == SyncOutbox.Status.PENDING


def test_channel_markup_is_applied_in_comparison_and_outbox(bl_channel, stock):
    from apps.channels.models import PricingRule

    PricingRule.objects.create(channel=bl_channel, name="Bricqer markup", basis="lot_price",
                               adjustment_pct=Decimal("10"), rounding="3dp")
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 501, "item": {"no": "75367-1", "type": "SET"}, "color_id": 0, "quantity": 3,
         "new_or_used": "U", "completeness": "C", "unit_price": "549.9890"},  # 499.99 + 10%
        {"inventory_id": 502, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 100,
         "new_or_used": "U", "unit_price": "0.0500"},  # markup missing here
    ]}
    session = FakeSession().add("GET", r"/inventories$", inventory)
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=session))
    assert [(d["external_id"], d["our_price"], d["base_price"]) for d in report.price_differences] == [
        ("502", "0.0550", "0.0500")]
    consume_fifo(stock["part"], 1)
    [row] = queue_lot(stock["part"], [bl_channel])
    assert row.price == Decimal("0.055")


def test_cent_even_rounding_matches_bricqer(bl_channel):
    from apps.channels.models import PricingRule
    from apps.channels.pricing import channel_price

    rule = PricingRule.objects.create(channel=bl_channel, name="Bricqer markup", basis="lot_price",
                                      adjustment_pct=Decimal("10"), rounding="cent_even")
    assert channel_price(Decimal("0.15"), bl_channel, rule) == Decimal("0.16")  # 0.165: tie, to even
    assert channel_price(Decimal("0.25"), bl_channel, rule) == Decimal("0.28")  # 0.275: tie, to even
    assert channel_price(Decimal("0.05"), bl_channel, rule) == Decimal("0.06")  # 0.055: tie, to even
    assert channel_price(Decimal("0.37"), bl_channel, rule) == Decimal("0.41")  # 0.407: nearest
    assert channel_price(Decimal("0.0545"), bl_channel, rule) == Decimal("0.06")  # 0.05995: nearest
    rule.rounding = "cent"
    assert channel_price(Decimal("0.15"), bl_channel, rule) == Decimal("0.17")


def test_a_half_cent_tie_rounded_either_way_is_no_difference(bl_channel):
    from apps.channels.models import PricingRule
    from apps.channels.pricing import rounding_tie_alternative

    rule = PricingRule.objects.create(channel=bl_channel, name="Bricqer markup", basis="lot_price",
                                      adjustment_pct=Decimal("10"), rounding="cent_even")
    assert rounding_tie_alternative(Decimal("36.35"), bl_channel, rule) == Decimal("39.99")  # 39.985
    assert rounding_tie_alternative(Decimal("3.05"), bl_channel, rule) == Decimal("3.35")  # 3.355
    assert rounding_tie_alternative(Decimal("0.37"), bl_channel, rule) is None  # 0.407: no tie


def test_same_item_in_two_lots_is_told_apart_by_quantity(bl_channel, stock):
    from apps.inventory.models import StockBatch

    part = stock["part"]
    twin = Lot.objects.create(item=part.item, color=part.color, condition="U", price=part.price,
                              managed_by=Lot.ManagedBy.OWN)
    from apps.purchasing.models import PurchaseLine

    b = StockBatch.objects.filter(lot=part).first()
    line = PurchaseLine.objects.create(purchase=b.purchase_line.purchase, item=part.item, color=part.color,
                                       condition="U", quantity=7, unit_cost=b.unit_cost)
    StockBatch.objects.create(lot=twin, purchase_line=line, quantity_received=7, quantity_remaining=7,
                              unit_cost=b.unit_cost, received_at=b.received_at)
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 601, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 7,
         "new_or_used": "U", "unit_price": "0.0500"},
        {"inventory_id": 602, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 100,
         "new_or_used": "U", "unit_price": "0.0500"},
    ]}
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
        "GET", r"/inventories$", inventory)))
    assert report.matched_by["quantity"] == 2 and not report.ambiguous
    assert Listing.objects.get(channel=bl_channel, lot=twin).external_id == "601"
    assert Listing.objects.get(channel=bl_channel, lot=part).external_id == "602"


def test_leftover_platform_lot_is_paired_with_our_unmatched_lot(bl_channel, stock):
    # The platform files our part 3001 under another number; colour, condition, quantity and price agree.
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 701, "item": {"no": "3001old", "type": "PART"}, "color_id": 11, "quantity": 100,
         "new_or_used": "U", "unit_price": "0.0500"},
        {"inventory_id": 702, "item": {"no": "9999", "type": "PART"}, "color_id": 11, "quantity": 5,
         "new_or_used": "U", "unit_price": "0.0500"},
    ]}
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
        "GET", r"/inventories$", inventory)))
    assert report.matched_by == {"pairing": 1}
    assert Listing.objects.get(channel=bl_channel, lot=stock["part"]).external_id == "701"
    assert [d["external_id"] for d in report.only_on_platform] == ["702"]


def test_units_reserved_for_open_orders_are_not_counted(bl_channel, stock):
    from datetime import datetime, timezone

    from apps.sales.models import OrderLine, SalesOrder

    part = stock["part"]
    part.managed_by = Lot.ManagedBy.BRICQER
    part.save()
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for n, status, qty in [(1, "to_pick", 6), (2, "awaiting_payment", 4), (3, "shipped", 50), (4, "cancelled", 30)]:
        order = SalesOrder.objects.create(number=n, channel=bl_channel, channel_order_ref=str(n), ordered_at=when,
                                          status=status)
        OrderLine.objects.create(order=order, lot=part, quantity=qty, unit_price=Decimal("0.05"))
    session = FakeSession().add("GET", r"/inventories$", INVENTORY)
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=session))
    # Bricqer holds 100 of which 10 reserved for the two open orders: BrickLink's 90 is right.
    assert report.quantity_differences == []


def test_marketplace_still_counting_an_open_order_is_its_own_difference(bl_channel, stock):
    from datetime import datetime, timezone

    from apps.sales.models import OrderLine, SalesOrder

    part = stock["part"]
    part.managed_by = Lot.ManagedBy.BRICQER
    part.save()
    order = SalesOrder.objects.create(number=808, channel=bl_channel, channel_order_ref="808",
                                      ordered_at=datetime(2026, 12, 1, tzinfo=timezone.utc), status="to_pick")
    OrderLine.objects.create(order=order, lot=part, quantity=10, unit_price=Decimal("0.05"))
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 701, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 100,
         "new_or_used": "U", "unit_price": "0.0500"}]}
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
        "GET", r"/inventories$", inventory)))
    # BeSync: 100 - 10 for order 808 = 90; BrickLink still shows 100
    assert report.quantity_differences == []
    [row] = report.reserved_differences
    assert (row["remote_quantity"], row["our_quantity"], row["orders"]) == (100, 90, [[order.pk, 808, "BrickLink"]])
    assert report.summary()["counts"]["reserved_differences"] == 1


def test_an_empty_platform_lot_does_not_take_our_lot_from_the_live_one(bl_channel, stock):
    part = stock["part"]
    Listing.objects.create(lot=part, channel=bl_channel, external_id="700")  # linked earlier to the old lot
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 700, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 0,
         "new_or_used": "U", "unit_price": "0.0500"},
        {"inventory_id": 701, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 100,
         "new_or_used": "U", "unit_price": "0.0500"},
    ]}
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
        "GET", r"/inventories$", inventory)))
    assert Listing.objects.get(channel=bl_channel, lot=part).external_id == "701"
    assert report.quantity_differences == [] and report.only_on_platform == []
    assert report.empty_on_platform == 1


def test_of_two_live_platform_lots_the_one_with_our_quantity_is_ours(bl_channel, stock):
    part = stock["part"]
    Listing.objects.create(lot=part, channel=bl_channel, external_id="800")  # linked earlier to an older listing
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 800, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 5,
         "new_or_used": "U", "unit_price": "0.0300"},
        {"inventory_id": 801, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 100,
         "new_or_used": "U", "unit_price": "0.0500"},
    ]}
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
        "GET", r"/inventories$", inventory)))
    assert Listing.objects.get(channel=bl_channel, lot=part).external_id == "801"
    assert report.quantity_differences == [] and report.price_differences == []
    assert [d["external_id"] for d in report.only_on_platform] == ["800"]  # a real extra listing to review


def test_unknown_platform_item_is_paired_by_condition_quantity_and_price(bl_channel, stock):
    from apps.channels.adapters.base import RemoteLot

    class Platform:
        def fetch_inventory(self):
            return [
                # our set (no markup on this channel), which the platform can't name
                RemoteLot("1191071", None, None, None, "U", "", 3, Decimal("499.9900"), remote_item_id="1191071"),
                RemoteLot("99", None, None, None, "U", "", 4, Decimal("1.0000"), remote_item_id="99"),
            ]

    report = compare_inventory(bl_channel, Platform())
    assert Listing.objects.get(channel=bl_channel, lot=stock["set"]).external_id == "1191071"
    assert report.matched_by["pairing"] == 1
    assert [d["external_id"] for d in report.unmapped_items] == ["99"]
    again = compare_inventory(bl_channel, Platform())  # the link holds next time
    assert again.matched_by["external_id"] == 1 and len(again.unmapped_items) == 1


def test_a_link_to_the_wrong_twin_lot_moves_to_the_twin_with_the_platform_quantity(bl_channel, stock):
    from apps.inventory.models import StockBatch
    from apps.purchasing.models import PurchaseLine

    part = stock["part"]
    twin = Lot.objects.create(item=part.item, color=part.color, condition="U", price=part.price,
                              managed_by=Lot.ManagedBy.OWN)
    b = StockBatch.objects.filter(lot=part).first()
    line = PurchaseLine.objects.create(purchase=b.purchase_line.purchase, item=part.item, color=part.color,
                                       condition="U", quantity=7, unit_cost=b.unit_cost)
    StockBatch.objects.create(lot=twin, purchase_line=line, quantity_received=7, quantity_remaining=7,
                              unit_cost=b.unit_cost, received_at=b.received_at)
    Listing.objects.create(lot=part, channel=bl_channel, external_id="900")  # earlier link to the wrong twin
    inventory = {"meta": {"code": 200}, "data": [
        {"inventory_id": 900, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 7,
         "new_or_used": "U", "unit_price": "0.0500"}]}
    report = compare_inventory(bl_channel, BrickLinkAdapter(bl_channel, session=FakeSession().add(
        "GET", r"/inventories$", inventory)))
    assert Listing.objects.get(channel=bl_channel, lot=twin).external_id == "900"
    assert report.quantity_differences == []
    assert part.id in [d["lot_id"] for d in report.only_in_our_stock]  # the twin that is not on the platform


def test_bricqer_prices_become_platform_prices():
    from apps.channels.pricing import bricqer_tie_alternative, from_bricqer

    assert from_bricqer(Decimal("104.13")) == Decimal("114.54")
    assert from_bricqer(Decimal("0.15")) == Decimal("0.16")  # 0.165: half to even, like Bricqer
    assert from_bricqer(Decimal("36.35")) == Decimal("39.98")  # 39.985 ...
    assert bricqer_tie_alternative(Decimal("39.98")) == Decimal("39.99")  # ... which Bricqer sometimes shows as 39.99
    assert bricqer_tie_alternative(Decimal("0.41")) is None  # 0.37 + 10% = 0.407: no tie


def test_folding_the_markup_keeps_platform_prices(db, bl_channel, stock):
    import importlib

    from django.apps import apps

    from apps.channels.models import PricingRule
    from apps.channels.pricing import channel_price
    from apps.inventory.models import Lot, LotPriceHistory

    rule = PricingRule.objects.create(channel=bl_channel, name="Markup on lot price", basis="lot_price",
                                      adjustment_pct=10, rounding="cent_even")
    before = {lot.pk: channel_price(lot.price, bl_channel) for lot in Lot.objects.all()}
    importlib.import_module("apps.inventory.migrations.0004_fold_platform_markup").fold(apps, None)
    rule.refresh_from_db()
    assert rule.is_active and rule.adjustment_pct == 0
    assert {lot.pk: lot.price for lot in Lot.objects.all()} == before  # 499.99 -> 549.99, 0.05 -> 0.06 (0.055 to even)
    assert {lot.pk: channel_price(lot.price, bl_channel) for lot in Lot.objects.all()} == before
    assert LotPriceHistory.objects.filter(source="platform markup folded in").count() == 2
