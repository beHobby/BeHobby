from datetime import datetime, timezone
from decimal import Decimal

import pytest
from django.contrib.auth.models import User

from apps.sales import picker
from apps.sales.models import OrderLine, PickSession, SalesOrder

from .test_picking import orders  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff(client, db):
    client.force_login(User.objects.create_superuser("yves", "y@example.org", "x"))
    return client


def _waiting(bl_channel, stock):
    o = SalesOrder.objects.create(number=1003, channel=bl_channel, channel_order_ref="1003",
                                  ordered_at=datetime(2026, 11, 21, tzinfo=timezone.utc))
    OrderLine.objects.create(order=o, lot=stock["part"], quantity=2, unit_price=Decimal("0.05"))
    return o


def test_groups_only_paid_orders_with_something_left_are_pickable(orders, bl_channel, stock):
    waiting = _waiting(bl_channel, stock)
    first, second = orders
    second.lines.filter(lot__isnull=False).update(picked_quantity=5)  # fully picked
    groups = picker.order_groups()
    assert [c.order for c in groups["to_pick"]] == [first]
    assert [c.order for c in groups["to_pack"]] == [second]
    assert [c.order for c in groups["waiting"]] == [waiting]
    assert picker.start([waiting.pk, second.pk]) is None


def test_multi_order_pick_lettered_by_order_and_walked_in_bin_order(orders):
    session = picker.start([o.pk for o in orders])
    assert [(o.number, letter) for o, letter, _ in picker.session_orders(session)] == [(1001, "A"), (1002, "B")]
    steps = picker.steps(session)
    assert [(s.bins, s.item, s.needed) for s in steps] == [("A01", "3001", 35), ("Z99", "75367-1", 1)]
    assert [(r.letter, r.line.quantity) for r in steps[0].rows] == [("A", 30), ("B", 5)]


def test_short_pick_moves_on_and_leaves_order_incomplete(orders):
    first, second = orders
    session = picker.start([o.pk for o in orders])
    step = picker.current(session)
    rows = {r.letter: r.line.pk for r in step.rows}
    picker.confirm(session, step, {rows["A"]: 28, rows["B"]: 5})
    step = picker.current(session)
    assert step.item == "75367-1"  # the short lot is passed, not asked again
    picker.confirm(session, step, {step.rows[0].line.pk: 1})
    assert picker.current(session) is None
    cards = {c.order.number: c for c in picker.order_groups()["to_pick"]}
    assert list(cards) == [1001] and cards[1001].incomplete and cards[1001].to_pick == 2
    assert [c.order for c in picker.order_groups()["to_pack"]] == [second]
    # a new pick of the incomplete order only asks for what is missing
    again = picker.steps(picker.start([first.pk]))
    assert [(s.item, s.needed - s.picked) for s in again] == [("3001", 2), ("75367-1", 0)]
    assert picker.current(picker.start([first.pk])).item == "3001"


def test_screens_pick_flow(staff, orders, bl_channel, stock):
    waiting = _waiting(bl_channel, stock)
    page = staff.get("/orders/")
    assert page.status_code == 200 and b"To be picked" in page.content
    assert f'value="{waiting.pk}"'.encode() not in page.content  # not selectable
    resp = staff.post("/orders/", {"order": [o.pk for o in orders] + [waiting.pk]})
    session = PickSession.objects.get()
    assert resp.url == f"/orders/pick/{session.pk}/" and set(session.orders.all()) == set(orders)
    page = staff.get(resp.url)
    assert page.status_code == 200 and b"A01" in page.content and b"Confirm and go to next item" in page.content
    step = picker.current(session)
    data = {"action": "confirm", "lot": step.lot.pk, **{f"q{r.line.pk}": r.line.quantity for r in step.rows}}
    staff.post(resp.url, data)
    step = picker.current(session)
    staff.post(resp.url, {"action": "confirm", "lot": step.lot.pk, f"q{step.rows[0].line.pk}": 1})
    page = staff.get(resp.url)
    assert b"Pick round done" in page.content and page.content.count(b"Complete") >= 2
    staff.post(resp.url, {"action": "finish"})
    session.refresh_from_db()
    assert session.finished_at is not None
    assert staff.get(f"/orders/pick/{session.pk}/print/").status_code == 200


def test_order_screen_actions(staff, orders, bl_channel, stock):
    waiting = _waiting(bl_channel, stock)
    url = f"/orders/order/{waiting.pk}/"
    assert b"Mark as paid" in staff.get(url).content
    staff.post(url + "action/", {"action": "paid"})
    waiting.refresh_from_db()
    assert waiting.status == "to_pick" and waiting.paid_at
    resp = staff.post(url + "action/", {"action": "pick"})
    assert resp.url.startswith("/orders/pick/")
    waiting.lines.update(picked_quantity=2)
    assert b"Reset picking" in staff.get(url).content
    staff.post(url + "action/", {"action": "pack"})
    staff.post(url + "action/", {"action": "ship", "carrier": "bpost", "tracking": "3S1", "weight_g": "120"})
    waiting.refresh_from_db()
    shipment = waiting.shipments.get()
    assert waiting.status == "shipped" and (shipment.tracking_number, shipment.weight_g) == ("3S1", 120)
    assert staff.get(url + "packing-list/").status_code == 200
    assert b"Buyer 1001" in staff.get(f"/orders/order/{orders[0].pk}/").content


def test_screens_need_staff(client):
    assert client.get("/orders/").status_code == 302


def test_numbers_instead_of_letters_and_settings_page(staff, orders):
    from apps.sales.models import PickerSettings

    staff.post("/orders/settings/", {"labels": "numbers", "confirm_with": "quantity"})
    prefs = PickerSettings.objects.get()
    assert (prefs.labels, prefs.confirm_with) == ("numbers", "quantity")
    session = picker.start([o.pk for o in orders])
    assert [label for _, label, _ in picker.session_orders(session, prefs.labels)] == ["1", "2"]
    page = staff.get(f"/orders/pick/{session.pk}/").content.decode()
    assert ">1</span>" in page and 'placeholder="30"' in page and 'value=""' in page
    assert b'checked' in staff.get("/orders/settings/").content


def test_more_than_ordered_is_capped_and_lower_is_marked_short(orders):
    session = picker.start([o.pk for o in orders])
    step = picker.current(session)
    rows = {r.letter: r.line for r in step.rows}
    picker.confirm(session, step, {rows["A"].pk: 99, rows["B"].pk: 3})
    rows["A"].refresh_from_db(), rows["B"].refresh_from_db()
    assert (rows["A"].picked_quantity, rows["A"].short_picked) == (30, False)
    assert (rows["B"].picked_quantity, rows["B"].short_picked) == (3, True)
    step = [s for s in picker.steps(session) if s.lot == step.lot][0]
    assert step.short and not step.done


def test_skipped_lot_makes_unpicked_order_incomplete(orders):
    second = orders[1]
    session = picker.start([second.pk])
    picker.skip(session, picker.current(session))
    card = [c for c in picker.order_groups()["to_pick"] if c.order == second][0]
    assert card.picked == 0 and card.incomplete
    picker.unpick(second)
    assert not picker._card(SalesOrder.objects.get(pk=second.pk)).incomplete


def test_change_quantity_total_or_left_after_picking(orders, stock):
    from apps.inventory.models import StockMovement

    lot = stock["part"]
    session = picker.start([o.pk for o in orders])
    step = picker.current(session)
    picker.confirm(session, step, {r.line.pk: r.line.quantity for r in step.rows})  # 35 in trays
    assert picker.in_trays(lot) == 35 and picker.in_bin(lot) == 65
    assert picker.set_quantity(lot, 60, "left") == -5  # 60 on the shelf + 35 in trays
    assert lot.quantity == 95
    assert picker.set_quantity(lot, 120, "total") == 25
    assert lot.quantity == 120 and lot.batches.get().quantity_received == 120
    moves = StockMovement.objects.filter(lot=lot, kind="stocktake").order_by("id")
    assert [(m.quantity, m.reference) for m in moves] == [(-5, "picker:left"), (25, "picker:total")]


def test_pick_screen_options_and_bin_audit(staff, orders, stock):
    from apps.inventory.models import Location

    session = picker.start([o.pk for o in orders])
    url = f"/orders/pick/{session.pk}/"
    page = staff.get(url).content.decode()
    assert "Count location A01" in page and "catalogitem.page?P=3001#T=S&amp;C=11" in page
    assert "brickowl.com/search/catalog?query=3001" in page
    step = picker.current(session)
    staff.post(url, {"action": "set_qty", "lot": step.lot.pk, "mode": "total", "value": "90"})
    assert stock["part"].quantity == 90
    assert "Total corrected" in staff.get(url).content.decode()  # shows in the log
    a01 = Location.objects.get(code="A01")
    audit = f"/orders/pick/{session.pk}/audit/{a01.pk}/"
    assert b"expected 90" in staff.get(audit).content
    resp = staff.post(audit, {f"c{stock['part'].pk}": "88"})
    assert resp.url == url and stock["part"].quantity == 88
    assert staff.post(audit, {f"c{stock['part'].pk}": ""}).status_code == 302 and stock["part"].quantity == 88


def test_condition_and_bin_filters_leave_lots_for_a_later_pick(orders, stock):
    from apps.sales.models import PickerSettings

    first = orders[0]
    session = picker.start([first.pk])
    prefs = PickerSettings(bins="a")  # only bins starting with A: the set in Z99 is left out
    all_steps = picker.steps(session, prefs=prefs)
    assert [(s.item, s.hidden) for s in all_steps] == [("3001", False), ("75367-1", True)]
    step = picker.current(session, all_steps)
    picker.confirm(session, step, {step.rows[0].line.pk: 30})
    assert picker.current(session, picker.steps(session, prefs=prefs)) is None
    card = picker._card(SalesOrder.objects.get(pk=first.pk))
    assert card.to_pick == 1 and not card.short  # still to pick, not marked short
    assert [s.hidden for s in picker.steps(session, prefs=PickerSettings(condition="N"))] == [True, True]


def test_pick_time_learned_from_confirmed_steps(orders):
    from datetime import timedelta

    session = picker.start([o.pk for o in orders])
    assert picker.seconds_per_lot() == picker.DEFAULT_SECONDS_PER_LOT
    PickSession.objects.filter(pk=session.pk).update(started_at=session.started_at - timedelta(seconds=40))
    session.refresh_from_db()
    step = picker.current(session)
    picker.confirm(session, step, {r.line.pk: r.line.quantity for r in step.rows})
    session.refresh_from_db()
    assert len(session.timings) == 1 and 39 <= session.timings[0] <= 45
    assert 39 <= picker.seconds_per_lot() <= 45
    first = [c for c in picker.order_groups()["to_pick"] if c.order == orders[0]][0]
    assert 39 <= first.seconds <= 45  # one lot left


def test_missing_stock_alert(orders, stock, staff):
    OrderLine.objects.filter(order=orders[0], lot=stock["part"]).update(quantity=98)  # 98 + 5 > 100
    missing = picker.missing_stock()
    assert list(missing) == [stock["part"].pk] and missing[stock["part"].pk][1:] == (103, 100)
    assert all(c.missing for c in picker.order_groups()["to_pick"])
    page = staff.get("/orders/").content.decode()
    assert "Not enough stock on the shelf for 1 lot" in page and "Stock short" in page
    assert "Orders this month" in page  # stats for admins


def test_settings_save_filters_and_order_page_shows_history(staff, orders):
    from apps.sales.models import Customer, PickerSettings

    staff.post("/orders/settings/", {"labels": "letters", "confirm_with": "enter", "condition": "U", "bins": "A, B"})
    prefs = PickerSettings.objects.get()
    assert (prefs.condition, prefs.bin_prefixes()) == ("U", ["A", "B"])
    c = Customer.objects.create(name="Jan")
    SalesOrder.objects.filter(pk__in=[o.pk for o in orders]).update(customer=c)
    SalesOrder.objects.filter(pk=orders[1].pk).update(ordered_at=datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert b"1 previous order" in staff.get(f"/orders/order/{orders[1].pk}/").content
    assert b"First order" in staff.get(f"/orders/order/{orders[0].pk}/").content


def test_pre_order_on_hold_is_not_pickable_until_released(staff, orders):
    first = orders[0]
    url = f"/orders/order/{first.pk}/"
    staff.post(url + "action/", {"action": "hold", "reason": "Pre-order", "until": "2027-01-15"})
    first.refresh_from_db()
    assert (first.hold_reason, str(first.hold_until)) == ("Pre-order", "2027-01-15")
    groups = picker.order_groups()
    assert [c.order for c in groups["on_hold"]] == [first] and first not in [c.order for c in groups["to_pick"]]
    assert picker.start([first.pk]) is None
    page = staff.get("/orders/").content.decode()
    assert page.index('id="waiting"') < page.index('id="on_hold"') < page.index('id="to_pick"') \
        < page.index('id="to_pack"') < page.index('id="packed"')
    assert "Pre-order · 15/01" in page
    assert b"Release: ready to pick" in staff.get(url).content
    staff.post(url + "action/", {"action": "release"})
    first.refresh_from_db()
    assert first.hold_reason == "" and first.hold_until is None
    assert first in [c.order for c in picker.order_groups()["to_pick"]]


def test_order_page_unlinked_line_can_be_linked_again_and_billing_shown(staff, orders, stock):
    from apps.sales.models import Address

    first = orders[0]
    line = first.lines.get(lot=stock["part"])
    OrderLine.objects.filter(pk=line.pk).update(lot=None, description="Brick 2 x 4", remote={
        "external_lot_id": "999", "item_type": "P", "number": "3001", "color_id": 11, "condition": "U"})
    SalesOrder.objects.filter(pk=first.pk).update(risk_flags=["unmatched_lines"], hold_reason="Item not in stock")
    bill = Address.objects.create(name="Buyer Billing", line1="Veldstraat 5", postal_code="9000", city="Gent",
                                  country=first.shipping_address.country)
    SalesOrder.objects.filter(pk=first.pk).update(billing_address=bill)
    url = f"/orders/order/{first.pk}/"
    page = staff.get(url).content.decode()
    assert "not linked to our stock" in page and "P 3001 · colour 11 · U" in page
    assert "Billing address" in page and "Veldstraat 5" in page and "Kerkstraat 1" in page
    staff.post(url + "action/", {"action": "relink"})
    line.refresh_from_db(), first.refresh_from_db()
    assert line.lot == stock["part"] and first.risk_flags == [] and first.hold_reason == ""
    page = staff.get(url).content.decode()
    assert "not linked" not in page and "A01" in page and "Ready" in page


def test_order_menu_cancel_archive_label_and_pull(staff, orders, monkeypatch):
    from apps.sales import order_import

    first, second = orders
    url = f"/orders/order/{first.pk}/"
    page = staff.get(url).content.decode()
    assert "Pull changes from BrickLink" in page and "Cancel order and restore stock" in page
    assert "Print address label" in page and f"/orders/order/{second.pk}/" in page  # sidebar
    assert b"Kerkstraat 1" in staff.get(url + "label/").content

    calls = []
    monkeypatch.setattr(order_import, "refresh_order", lambda o: calls.append(o.channel_order_ref))
    staff.post(url + "action/", {"action": "pull"})
    assert calls == ["1001"]

    staff.post(url + "action/", {"action": "cancel"})
    first.refresh_from_db()
    assert first.status == "cancelled"
    staff.post(f"/orders/order/{second.pk}/action/", {"action": "archive"})
    second.refresh_from_db()
    assert second.archived_at is not None and not any(picker.order_groups().values())




def test_unlinked_line_shows_platform_picture(staff, orders):
    OrderLine.objects.create(order=orders[0], quantity=1, unit_price=Decimal("89.99"), description="Daily Bugle",
                             remote={"item_type": "S", "number": "76342-1", "condition": "N"})
    page = staff.get(f"/orders/order/{orders[0].pk}/").content.decode()
    assert "https://img.bricklink.com/ItemImage/SN/0/76342-1.png" in page


def test_order_summary_counts_lots_and_items_by_condition(staff, orders):
    page = staff.get(f"/orders/order/{orders[0].pk}/").content.decode()
    assert "Order summary" in page and "Administration" not in page
    assert "<td>Lots:</td><td>0</td><td>2</td><td>2</td>" in page  # set + part, both used
    assert "<td>Items:</td><td>0</td><td>31</td><td>31</td>" in page


def test_payments_in_parts_and_outstanding(staff, orders):
    from apps.sales.models import Payment

    first = orders[0]
    SalesOrder.objects.filter(pk=first.pk).update(grand_total=Decimal("20.00"))
    url = f"/orders/order/{first.pk}/"
    staff.post(url + "action/", {"action": "payment", "amount": "12,50", "method": "PayPal", "date": "2026-12-01"})
    first.refresh_from_db()
    assert first.payment_state == "partial" and first.outstanding == Decimal("7.50")
    page = staff.get(url).content.decode()
    assert "Partially paid" in page and "Outstanding" in page and "7.50" in page
    assert "Part paid" in staff.get("/orders/").content.decode()
    staff.post(url + "action/", {"action": "payment", "amount": "7.50", "method": "Bank transfer"})
    first.refresh_from_db()
    assert first.payment_state == "paid" and Payment.objects.filter(order=first).count() == 2


def test_mark_batch_paid_with_method(staff, orders, stock):
    from apps.sales.models import Payment

    first = orders[0]
    url = f"/orders/order/{first.pk}/"
    staff.post(url + "action/", {"action": "add_item", "lot": stock["part"].pk, "quantity": "10", "price": "0.50",
                                 "batch": "2"})
    first.refresh_from_db()
    batch1 = sum(l.line_total for l in first.lines.filter(batch=1))
    SalesOrder.objects.filter(pk=first.pk).update(grand_total=batch1 + Decimal("3.00") + Decimal("5.00"),
                                                   status="awaiting_payment", paid_at=None)
    first.refresh_from_db()
    parts = first.batch_parts()
    assert [p["due"] for p in parts] == [batch1 + Decimal("3.00"), Decimal("5.00")]  # shipping sits on batch 1
    page = staff.get(url).content.decode()
    assert 'id="paydlg"' in page and "Which part:" in page and "PayPal" in page and "Bancontact Pay" in page and "Internal offset" in page
    # batch 2 paid on its own, by PayPal
    staff.post(url + "action/", {"action": "paid", "batch": "2", "method": "PayPal"})
    p = Payment.objects.get(order=first)
    assert (p.batch, p.amount, p.method) == (2, Decimal("5.00"), "PayPal")
    first = SalesOrder.objects.get(pk=first.pk)
    assert [x["outstanding"] for x in first.batch_parts()] == [batch1 + Decimal("3.00"), 0]
    assert first.payment_state == "partial"
    # part of batch 1 in cash, then the rest without choosing a part
    staff.post(url + "action/", {"action": "paid", "batch": "1", "amount": "2", "method": "Cash"})
    first = SalesOrder.objects.get(pk=first.pk)
    assert first.batch_parts()[0]["outstanding"] == batch1 + Decimal("1.00")
    staff.post(url + "action/", {"action": "paid", "method": "Bank transfer"})
    first = SalesOrder.objects.get(pk=first.pk)
    assert first.payment_state == "paid" and all(x["outstanding"] == 0 for x in first.batch_parts())
    assert sorted(Payment.objects.filter(order=first).values_list("method", flat=True)) == ["Bank transfer", "Cash", "PayPal"]


def test_add_item_to_order_as_new_batch(staff, orders, stock):
    first = orders[0]
    url = f"/orders/order/{first.pk}/"
    page = staff.get(url + "?find=3001").content.decode()
    assert "New batch 2" in page and "100 in stock" in page
    staff.post(url + "action/", {"action": "add_item", "lot": stock["part"].pk, "quantity": "4", "price": "0.06",
                                 "batch": "2"})
    line = first.lines.get(batch=2)
    assert (line.lot, line.quantity, str(line.unit_price)) == (stock["part"], 4, "0.0600")
    page = staff.get(url).content.decode()
    assert "Batch 1" in page and "Batch 2" in page and "added by yves" in page
    assert picker._card(SalesOrder.objects.get(pk=first.pk)).to_pick == 35


def test_pickup_point_filled_in_later(staff, orders):
    from apps.sales.models import Address

    first = orders[0]
    billing = first.shipping_address
    SalesOrder.objects.filter(pk=first.pk).update(shipping_method="Mondial Relay pick-up point",
                                                  billing_address=billing, shipping_address=None)
    url = f"/orders/order/{first.pk}/"
    page = staff.get(url).content.decode()
    assert "Pick-up point not known yet" in page and "Fill in the pick-up point" in page
    assert "Pick-up point not known yet" in staff.get(url + "packing-list/").content.decode()
    staff.post(url + "action/", {"action": "set_pickup", "point_id": "BE12345", "point_name": "Press Shop Leuven",
                                 "line1": "Bondgenotenlaan 1", "postal_code": "3000", "city": "Leuven",
                                 "country": "be"})
    first = SalesOrder.objects.get(pk=first.pk)
    a = first.shipping_address
    assert (a.name, a.company, a.city, a.country_id, first.pickup_point_id) == (
        billing.name, "Press Shop Leuven", "Leuven", "BE", "BE12345")
    assert first.billing_address == billing and not first.needs_pickup_point
    page = staff.get(url).content.decode()
    assert "Press Shop Leuven" in page and "Change the pick-up point" in page
    assert Address.objects.filter(company="Press Shop Leuven").count() == 1


def test_paid_on_platform_without_payment_records_counts_as_paid(orders):
    first = SalesOrder.objects.get(pk=orders[0].pk)
    assert first.status == "to_pick" and not first.payments.exists()
    assert first.payment_state == "paid" and first.outstanding == 0


def test_split_buyer_address_for_older_orders(orders):
    from apps.sales.order_import import split_buyer_address

    first = SalesOrder.objects.get(pk=orders[0].pk)
    addr = first.shipping_address_id
    first.shipping_method = "Mondial Relay pick-up point"
    assert first.channel.kind == "bricklink" and split_buyer_address(first)
    assert first.billing_address_id == addr and first.shipping_address_id is None
    assert not split_buyer_address(first)  # only once


def test_picker_page_route_filters_and_start(staff, orders):
    from apps.sales.models import PickerSettings, PickSession

    page = staff.get("/orders/picker/").content.decode()
    assert "Tap the orders you would like to pick" in page and "Pick 0 orders" in page
    assert page.count('name="order"') == 2 and "2 orders total" in page
    assert 'LABELS = "letters"' in page and '#c8344a' in page and 'data-num="1001"' in page
    # route: only bins starting with Z -> only the order with the set in Z99
    staff.post("/orders/picker/", {"action": "route", "condition": "", "bins": "z", "reverse": "1"})
    prefs = PickerSettings.objects.get()
    assert prefs.bins == "z" and prefs.reverse_route
    page = staff.get("/orders/picker/").content.decode()
    assert page.count('name="order"') == 1 and "1 order total" in page
    # sorting and search
    assert staff.get("/orders/picker/?q=nobody").content.decode().count('name="order"') == 0
    # reverse route walks the bins backwards
    staff.post("/orders/picker/", {"action": "route", "condition": "", "bins": "", "reverse": "1"})
    session = picker.start([o.pk for o in orders])
    assert [s.bins for s in picker.steps(session, prefs=PickerSettings.objects.get())] == ["Z99", "A01"]
    # start a pick, or start it and print the list
    r = staff.post("/orders/picker/", {"order": [orders[0].pk], "action": "pick"})
    assert r.status_code == 302 and "/pick/" in r.url
    r = staff.post("/orders/picker/", {"order": [orders[1].pk], "action": "print"})
    assert r.url.endswith("/print/") and PickSession.objects.count() == 3
    assert 'class="on">Picker</a>' in staff.get("/orders/picker/").content.decode()


def test_picker_page_keeps_the_place_chosen_when_selecting(staff, orders):
    from apps.sales.models import PickSession

    first, second = orders
    # selected the later order first: it is A, the other B, also in the pick itself
    staff.post("/orders/picker/", {"order": [first.pk, second.pk], "slots": f"{second.pk}:0,{first.pk}:1"})
    session = PickSession.objects.get()
    assert [(o.pk, letter) for o, letter, _ in picker.session_orders(session)] == [(second.pk, "A"), (first.pk, "B")]
    assert {r.order.pk: r.letter for r in picker.steps(session)[0].rows} == {second.pk: "A", first.pk: "B"}
    # a freed place stays free: only C chosen -> C
    s2 = picker.start([first.pk], slots={first.pk: 2})
    assert [letter for _, letter, _ in picker.session_orders(s2)] == ["C"]
    assert picker.parse_slots("5:0, x:1,7:2") == {5: 0, 7: 2}


def test_picker_page_all_orders_can_pick_unpaid_and_on_hold(staff, orders):
    from apps.sales.models import PickSession

    first, second = orders
    SalesOrder.objects.filter(pk=first.pk).update(status="awaiting_payment", paid_at=None)
    SalesOrder.objects.filter(pk=second.pk).update(hold_reason="Pre-order")
    assert staff.get("/orders/picker/").content.decode().count('name="order"') == 0  # pickable only: none
    page = staff.get("/orders/picker/?show=all").content.decode()
    assert page.count('name="order"') == 2 and "Unpaid" in page and "On hold" in page
    # chosen on purpose from "all": e.g. collected and paid at the door
    staff.post("/orders/picker/?show=all", {"order": [first.pk, second.pk], "show": "all"})
    assert set(PickSession.objects.get().orders.values_list("pk", flat=True)) == {first.pk, second.pk}
    # without "all", unpaid / on hold orders are still refused
    assert picker.start([first.pk, second.pk]) is None


def test_pick_box_shows_batch_when_order_has_several(staff, orders, stock):
    from apps.sales.models import OrderLine

    first = orders[0]
    OrderLine.objects.create(order=first, lot=stock["part"], description="3001", quantity=2, unit_price=1, batch=2)
    session = picker.start([first.pk])
    page = staff.get(f"/orders/pick/{session.pk}/").content.decode()
    assert "Batch 1" in page and "Batch 2" in page
    second = picker.start([orders[1].pk])
    assert 'class="batchtag"' not in staff.get(f"/orders/pick/{second.pk}/").content.decode()


def test_internal_note_on_order_page_and_while_picking(staff, orders):
    order = orders[0]
    url = f"/orders/order/{order.pk}/"
    assert b"Messages &amp; notes" in staff.get(url).content
    staff.post(url + "action/", {"action": "add_note", "note": "Batch 2 in a separate bag"})
    note = order.messages.get()
    assert (note.kind, note.author) == ("internal", "yves")
    assert b"Batch 2 in a separate bag" in staff.get(url).content
    assert "📝 note".encode() in staff.get("/orders/picker/").content
    resp = staff.post("/orders/", {"order": [order.pk]})
    assert "📝 Batch 2 in a separate bag".encode() in staff.get(resp.url).content
    staff.post(url + "action/", {"action": "delete_note", "note_id": note.pk})
    assert not order.messages.exists()


def test_leave_pauses_the_clock_and_stop_ends_the_session(staff, orders):
    from datetime import timedelta

    from django.utils import timezone

    resp = staff.post("/orders/", {"order": [orders[0].pk]})
    session = PickSession.objects.get()
    staff.get(resp.url)
    staff.post(resp.url, {"action": "leave"})
    session.refresh_from_db()
    assert session.paused_at is not None
    page = staff.get("/orders/picker/").content
    assert b"paused" in page and b"Stop" in page
    # two minutes away, then back: the first step must not count the time away
    PickSession.objects.filter(pk=session.pk).update(paused_at=timezone.now() - timedelta(minutes=2),
                                                     last_step_at=timezone.now() - timedelta(minutes=3))
    staff.get(resp.url)
    session.refresh_from_db()
    assert session.paused_at is None and timezone.now() - session.last_step_at < timedelta(seconds=5)
    step = picker.current(session)
    staff.post(resp.url, {"action": "confirm", "lot": step.lot.pk, **{f"q{r.line.pk}": 1 for r in step.rows}})
    session.refresh_from_db()
    assert session.timings and session.timings[0] < 60
    staff.post(resp.url, {"action": "stop"})
    session.refresh_from_db()
    assert session.finished_at is not None
    assert b"Resume previous session" not in staff.get("/orders/picker/").content


def test_carrier_shown_as_badge(staff, orders):
    from apps.sales.templatetags.sales_tags import carrier_badge, carrier_of

    assert carrier_of("Mondial Relay pick-up point")[0] == "mondialrelay"
    assert carrier_of("Groups shipping") is None  # "ups" only as a word
    order = orders[0]
    order.shipping_method = "Mondial Relay pick-up point"
    order.save()
    html = str(carrier_badge(order))
    assert "Mondial Relay" in html and "Pick-up point" in html
    page = staff.get("/orders/picker/").content.decode()
    assert 'class="cbadge"' in page and 'title="Mondial Relay pick-up point"' in page


def test_order_page_shows_total_and_unique_items_with_stats_popover(staff, orders):
    page = staff.get(f"/orders/order/{orders[0].pk}/").content.decode()
    assert "Total items" in page and "Unique items" in page and 'title="Statistics"' in page
    assert "<th>New</th><th>Used</th><th>Total</th>" in page.replace("\n", "")


def test_unpaid_badge_colour_by_age(orders):
    from datetime import timedelta

    from django.utils import timezone

    order = orders[0]
    for days, tone in [(2, "muted"), (7, "warn"), (13, "warn"), (14, "bad"), (30, "bad")]:
        order.ordered_at = timezone.now() - timedelta(days=days, hours=1)
        assert order.unpaid_tone == tone, days


def test_marketplace_pricing_in_settings(staff, bl_channel, stock):
    from apps.channels.models import Listing, SyncOutbox
    from apps.channels.pricing import channel_price

    page = staff.get("/orders/settings/")
    assert "Marketplace pricing" in page.content.decode() and (bl_channel, 100) in page.context["marketplaces"]
    Listing.objects.create(lot=stock["part"], channel=bl_channel, external_id="1")
    resp = staff.post("/orders/settings/", {"action": "marketplace_pricing", f"pct_{bl_channel.pk}": "115"}, follow=True)
    assert "BrickLink 115%" in resp.content.decode()
    assert channel_price(Decimal("10"), bl_channel) == Decimal("11.50")
    assert SyncOutbox.objects.filter(listing__channel=bl_channel).exists()  # the new price goes out
    resp = staff.post("/orders/settings/", {"action": "marketplace_pricing", f"pct_{bl_channel.pk}": "abc"}, follow=True)
    assert "Not a percentage" in resp.content.decode() and channel_price(Decimal("10"), bl_channel) == Decimal("11.50")


def test_each_section_lists_newest_order_first(orders):
    """Yves 6 Dec: on the Orders page every section is newest first."""
    first, second = orders
    SalesOrder.objects.filter(pk=first.pk).update(ordered_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    SalesOrder.objects.filter(pk=second.pk).update(ordered_at=datetime(2026, 12, 5, tzinfo=timezone.utc))
    assert [c.order.pk for c in picker.order_groups()["to_pick"]] == [second.pk, first.pk]
