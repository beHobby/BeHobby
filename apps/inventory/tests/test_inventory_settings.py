from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.urls import reverse

from apps.catalog.models import CatalogItem
from apps.inventory import services
from apps.inventory.models import InventorySettings, Lot, StockMovement
from apps.inventory.tests.test_repricing import guide
from apps.purchasing.brickstore import draft_purchase_from_bsx, parse_bsx
from apps.purchasing.posting import post_purchase


@pytest.fixture
def staff(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True))
    return client


def bsx(*items):
    rows = "".join(
        f"<Item><ItemID>{n}</ItemID><ItemTypeID>{t}</ItemTypeID><ColorID>{c}</ColorID><Qty>{q}</Qty>"
        f"<Price>{p}</Price><Condition>{cond}</Condition><Remarks>{loc}</Remarks><Comments>{com}</Comments>"
        f"<Cost>0.01</Cost></Item>" for n, t, c, q, p, cond, loc, com in items)
    return parse_bsx(f"<BrickStoreXML><Inventory>{rows}</Inventory></BrickStoreXML>".encode())


def put_in_stock(*items):
    return post_purchase(draft_purchase_from_bsx(bsx(*items)))


def bins(lot):
    return list(lot.lotlocation_set.order_by("-is_primary", "location__code").values_list("location__code", flat=True))


def setting(**kw):
    s = InventorySettings.current()
    for k, v in kw.items():
        setattr(s, k, v)
    s.save()


def test_settings_tab_saves(staff, db):
    page = staff.get(reverse("sales:settings"))
    assert "Save inventory settings" in page.content.decode() and "One bin per lot" in page.content.decode()
    staff.post(reverse("sales:settings"), {"action": "inventory", "location_strategy": "one", "new_lot_price": "formula",
                                           "uppercase_locations": "1", "lock_price_with_comment": "1"})
    s = InventorySettings.current()
    assert (s.location_strategy, s.new_lot_price, s.uppercase_locations, s.suggest_old_location,
            s.lock_price_with_comment, s.new_lots_listed) == ("one", "formula", True, False, True, False)


def test_uppercase_and_several_bins(stock):
    services.set_locations(stock["part"], ["A12"])
    put_in_stock(("3001", "P", 11, 10, "0.05", "U", "b7", ""))
    assert bins(stock["part"]) == ["A12", "B7"]  # several bins: added, the old one stays
    services.set_locations(stock["part"], ["c1"])
    assert bins(stock["part"]) == ["C1"]
    setting(uppercase_locations=False)
    services.set_locations(stock["part"], ["c1"])
    assert bins(stock["part"]) == ["c1"]


def test_one_bin_per_lot_moves_the_lot(stock):
    setting(location_strategy="one")
    services.set_locations(stock["part"], ["A12"])
    put_in_stock(("3001", "P", 11, 10, "0.05", "U", "B7", ""))
    assert bins(stock["part"]) == ["B7"]
    assert StockMovement.objects.filter(lot=stock["part"], kind="move").exists()
    put_in_stock(("3001", "P", 11, 5, "0.05", "U", "", ""))  # no bin: stays in B7
    assert bins(stock["part"]) == ["B7"]


def test_old_bin_for_items_that_come_back(staff, stock):
    part = stock["part"]
    services.set_locations(part, ["A12"])
    Lot.objects.filter(pk=part.pk).update(status=Lot.Status.ARCHIVED)
    purchase = draft_purchase_from_bsx(bsx(("3001", "P", 11, 10, "0.05", "U", "", "")))
    page = staff.get(reverse("inventory:purchase", args=[purchase.pk]))
    assert "A12 (old bin)" in page.content.decode()
    (new,) = post_purchase(purchase)
    assert new.pk != part.pk and bins(new) == ["A12"]

    setting(suggest_old_location=False)
    Lot.objects.filter(pk=new.pk).update(status=Lot.Status.ARCHIVED)
    (newer,) = put_in_stock(("3001", "P", 11, 10, "0.05", "U", "", ""))
    assert bins(newer) == []


def test_lock_price_with_comment_and_stockroom(stock):
    put_in_stock(("3003", "P", 11, 4, "0.10", "N", "A1", "Printed"), ("3004", "P", 11, 4, "0.10", "N", "A1", ""))
    assert not Lot.objects.get(item__number="3003").price_locked  # off by default
    setting(lock_price_with_comment=True, new_lots_listed=False)
    put_in_stock(("3005", "P", 11, 4, "0.10", "N", "A1", "Printed"), ("3006", "P", 11, 4, "0.10", "N", "A1", ""))
    a, b = Lot.objects.get(item__number="3005"), Lot.objects.get(item__number="3006")
    assert a.price_locked and not b.price_locked and not a.is_listed and not b.is_listed
    services.update_lot(b, comments="Small scratch", price_locked=False)
    b.refresh_from_db()
    assert b.price_locked


def test_new_lot_price_from_the_formula(stock):
    setting(new_lot_price="formula")
    item = CatalogItem.objects.create(item_type="P", number="3010", name="Brick 1 x 4")
    guide(SimpleNamespace(item=item, color_id=11, condition="N"), sold_qty=600, stock_qty=600, avg="0.20")
    put_in_stock(("3010", "P", 11, 10, "0.05", "N", "A1", ""), ("3011", "P", 11, 10, "0.07", "N", "A1", ""))
    priced, no_data = Lot.objects.get(item__number="3010"), Lot.objects.get(item__number="3011")
    assert priced.price != Decimal("0.0500") and priced.smart_price == priced.price
    assert no_data.price == Decimal("0.0700")


def test_more_settings_save(staff, db):
    from apps.inventory.models import PricingFormula

    staff.post(reverse("sales:settings"), {"action": "inventory", "cost_spread": "guide", "safety_pct": "5",
                                           "safety_min_qty": "50", "auto_fix_sync": "1", "archive_after_months": "6",
                                           "price_floor": "10", "location_strategy": "several", "new_lot_price": "file"})
    s = InventorySettings.current()
    assert (s.cost_spread, s.safety_pct, s.safety_min_qty, s.auto_fix_sync, s.low_stock_alerts,
            s.archive_after_months) == ("guide", 5, 50, True, False, 6)
    assert PricingFormula.current().min_markup_pct == 10
    page = staff.post(reverse("sales:settings"), {"action": "inventory", "safety_pct": "80"}, follow=True)
    assert "Not saved" in page.content.decode() and InventorySettings.current().safety_pct == 5


def test_safety_margin_from_a_quantity(stock, bl_channel):
    from apps.channels.outbox import target_for

    assert bl_channel.shown_quantity(400) == 400
    setting(safety_pct=5, safety_min_qty=50)
    bl_channel = type(bl_channel).objects.get(pk=bl_channel.pk)  # the settings are read once per channel object
    assert [bl_channel.shown_quantity(q) for q in (40, 49, 50, 400)] == [40, 49, 48, 380]
    bl_channel.safety_stock = 2
    assert bl_channel.shown_quantity(40) == 38 and bl_channel.shown_quantity(400) == 378
    bl_channel.safety_stock = 0
    assert target_for(stock["part"], bl_channel)[0] == 95  # 100 in stock


def test_auto_fix_queues_differences_on_live_marketplaces(stock, bl_channel):
    from apps.channels.adapters.base import RemoteLot
    from apps.channels.models import Channel, SyncOutbox
    from apps.channels.shadow import compare_inventory

    class Adapter:
        def fetch_inventory(self):
            return [RemoteLot("501", "P", "3001", 11, "U", "", 90, Decimal("0.05")),
                    RemoteLot("502", "S", "75367-1", 0, "U", "C", 3, Decimal("499.99"))]

    assert compare_inventory(bl_channel, Adapter()).auto_fixed == 0  # setting off
    setting(auto_fix_sync=True)
    assert compare_inventory(bl_channel, Adapter()).auto_fixed == 0  # shadow mode: never
    bl_channel.mode = Channel.Mode.LIVE
    bl_channel.save()
    report = compare_inventory(bl_channel, Adapter())
    assert report.auto_fixed == 1 and "Fixed automatically" in "\n".join(report.as_lines())
    assert SyncOutbox.objects.get(listing__lot=stock["part"]).quantity == 100


def test_cost_spread(stock):
    from apps.purchasing.posting import allocate_by_price

    def spread(how):
        setting(cost_spread=how)
        purchase = draft_purchase_from_bsx(bsx(("3020", "P", 11, 10, "0.30", "N", "A1", ""),
                                               ("3021", "P", 11, 10, "0.10", "N", "A1", "")),
                                           invoice_total=Decimal("4.00"))
        allocate_by_price(purchase)
        return [l.unit_cost for l in purchase.lines.order_by("item__number")]

    assert spread("equal") == [Decimal("0.2000"), Decimal("0.2000")]
    assert spread("price") == [Decimal("0.3000"), Decimal("0.1000")]
    item = CatalogItem.objects.get(number="3021")
    guide(SimpleNamespace(item=item, color_id=11, condition="N"), sold_qty=10, stock_qty=10, avg="0.30")
    assert spread("guide") == [Decimal("0.2000"), Decimal("0.2000")]  # 3020 has no market data: its price


def test_price_floor_and_low_stock(staff, stock):
    from apps.channels.status import problems
    from apps.inventory.models import PricingFormula

    part = stock["part"]  # cost 0.02, price 0.05 incl. VAT
    url = reverse("inventory:list")
    assert not staff.get(url, {"floor": "below"}).context["page"].object_list
    PricingFormula.objects.update(min_markup_pct=150)  # floor = 0.02 x 2.5 x 1.21 = 0.0605
    rows = list(staff.get(url, {"floor": "below", "type": "P"}).context["page"].object_list)
    assert [r.pk for r in rows] == [part.pk]
    p = {x.key: x for x in problems([], [])}
    assert "below cost + 150% + VAT" in p["below_cost"].title

    Lot.objects.filter(pk=part.pk).update(reorder_point=100)
    assert [r.pk for r in staff.get(url, {"low": "yes"}).context["page"].object_list] == [part.pk]
    assert "low_stock" in {x.key for x in problems([], [])}
    setting(low_stock_alerts=False)
    assert "low_stock" not in {x.key for x in problems([], [])}


def test_archive_sold_out_lots(stock):
    from datetime import timedelta

    from django.utils import timezone

    from apps.inventory.rules import archive_sold_out

    part = stock["part"]
    services.consume_fifo(part, 100)
    assert archive_sold_out() == 0  # off
    setting(archive_after_months=6)
    assert archive_sold_out() == 0  # sold out today
    StockMovement.objects.filter(lot=part).update(at=timezone.now() - timedelta(days=200))
    assert archive_sold_out() == 1
    part.refresh_from_db()
    assert part.status == Lot.Status.ARCHIVED and stock["set"].status == Lot.Status.ACTIVE


def test_low_stock_rules_by_sell_through(staff, stock):
    from apps.channels.status import problems
    from apps.inventory.rules import low_stock_rules, rule_for

    staff.post(reverse("sales:settings"), {"action": "inventory", "low_stock_alerts": "1",
                                           "rule_from": ["40", "70", ""], "rule_to": ["69", "", ""],
                                           "rule_parts": ["100", "150", "3"], "rule_other": ["", "5", ""]})
    assert InventorySettings.current().low_stock_rules == [[70, 100, 150, 5], [40, 69, 100, None]]
    rules = low_stock_rules()
    assert rule_for("P", 80, rules) == (150, 70, 100) and rule_for("P", 50, rules) == (100, 40, 69)
    assert rule_for("S", 80, rules) == (5, 70, 100) and rule_for("S", 50, rules) is None
    assert rule_for("P", 10, rules) is None
    bad = staff.post(reverse("sales:settings"), {"action": "inventory", "rule_from": ["60"], "rule_to": ["20"],
                                                 "rule_parts": ["1"], "rule_other": [""]}, follow=True)
    assert "the first number must be the lowest" in bad.content.decode()
    assert len(InventorySettings.current().low_stock_rules) == 2

    part, set_lot = stock["part"], stock["set"]  # 100 parts, 3 sets
    from apps.inventory import repricing

    guide(part, sold_qty=500, stock_qty=500, avg="0.05")  # sell-through 50%
    guide(set_lot, sold_qty=90, stock_qty=10, avg="500")  # 90%
    repricing.store_all()
    url = reverse("inventory:list")
    assert {r.pk for r in staff.get(url, {"low": "yes"}).context["page"].object_list} == {part.pk, set_lot.pk}
    Lot.objects.filter(pk=part.pk).update(reorder_point=20)  # its own number wins
    assert [r.pk for r in staff.get(url, {"low": "yes"}).context["page"].object_list] == [set_lot.pk]
    assert "1 lot low on stock" in {x.key: x for x in problems([], [])}["low_stock"].title
    page = staff.get(reverse("inventory:lot", args=[set_lot.pk])).content.decode()
    assert "5 (rule)" in page and "70–100%" in page
