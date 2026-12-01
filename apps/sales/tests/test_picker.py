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
