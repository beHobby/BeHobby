from datetime import date
from decimal import Decimal

import pytest
from django.utils import timezone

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
    # BrickLink's one address is the buyer's; Mondial Relay = pick-up point, filled in later
    assert order.billing_address.country_id == "BE" and order.shipping_address is None and order.is_pickup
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
    assert order.currency == "USD" and order.grand_total == Decimal(60)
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


def test_paid_order_with_item_not_in_stock_goes_on_hold(woo_channel, stock):
    other = {**WOO_ORDER["line_items"][0], "sku": "S76342-1N0", "name": "Spider-Man vs. Mysterio"}
    order = _woo(woo_channel, status="on-hold", date_paid_gmt="2026-11-30T21:20:00", line_items=[other])
    assert order.status == "to_pick" and order.hold_reason == "Item not in stock"
    assert order.risk_flags == ["unmatched_lines"] or "unmatched_lines" in order.risk_flags


def _bh_pre_order(released=None, status="pre-ordered"):
    line = {**WOO_ORDER["line_items"][0], "sku": "S76342-1N0", "name": "Spider-Man vs. Mysterio",
            "meta_data": [{"key": "_bh_preorder_line", "value": "yes"},
                          {"key": "Précommande", "value": "Attendu en stock : 3 décembre 2026",
                           "display_value": "Attendu en stock : 3 décembre 2026"}]}
    meta = [{"key": "_bh_preorder", "value": "yes"}] + ([{"key": "_bh_po_released", "value": released}] if released else [])
    return dict(status=status, date_paid_gmt="2026-11-30T21:20:00", line_items=[line], meta_data=meta)


def test_expected_date_in_several_languages():
    from apps.channels.adapters.woocommerce import expected_date

    assert str(expected_date("Expected in stock: 3 December 2026")) == "2026-12-03"
    assert str(expected_date("Voraussichtlich auf Lager: 3. Dezember 2026")) == "2026-12-03"
    assert str(expected_date("Attendu en stock : 3 décembre 2026")) == "2026-12-03"
    assert expected_date("soon") is None


def test_behobby_pre_order_held_then_released_and_linked_when_stock_arrives(woo_channel, stock):
    from apps.catalog.models import CatalogItem, Color
    from apps.inventory.models import Lot

    order = _woo(woo_channel, **_bh_pre_order())
    assert (order.status, order.hold_reason, str(order.hold_until)) == ("to_pick", "Pre-order", "2026-12-03")
    assert order.lines.get().lot is None
    # the set comes in and is released on the shop (status back to processing)
    item = CatalogItem.objects.create(item_type="S", number="76342-1", name="Daily Bugle")
    lot = Lot.objects.create(item=item, color=Color.objects.get(id=0), condition="N", price=Decimal("89.99"))
    order = _woo(woo_channel, **_bh_pre_order(released="2026-12-03 09:00", status="processing"))
    assert (order.status, order.hold_reason, order.hold_until) == ("to_pick", "", None)
    assert order.lines.get().lot == lot and "unmatched_lines" not in order.risk_flags


def test_awaiting_order_808_case_becomes_held_pre_order(woo_channel, stock):
    order = _woo(woo_channel, status="pending", date_paid_gmt=None, line_items=_bh_pre_order()["line_items"])
    assert order.status == "awaiting_payment"
    order = _woo(woo_channel, **_bh_pre_order())
    assert (order.status, order.hold_reason) == ("to_pick", "Pre-order")


def test_refresh_order_reads_one_order_again(woo_channel, stock):
    from apps.sales.order_import import refresh_order

    order = _woo(woo_channel, status="pending", date_paid_gmt=None)
    adapter = WooCommerceAdapter(woo_channel, session=FakeSession().add(
        "GET", r"/orders/5001$", {**WOO_ORDER, "status": "processing"}))
    refresh_order(order, adapter)
    order.refresh_from_db()
    assert order.status == "to_pick"


def test_bricklink_second_batch_added_later_and_paid_in_two_parts(bl_channel, stock):
    from apps.sales.models import Payment

    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders()))
    order = SalesOrder.objects.get()
    assert set(order.lines.values_list("batch", flat=True)) == {1}
    assert [p.amount for p in Payment.objects.filter(order=order)] == [Decimal("5.5")]

    later = (FakeSession()
             .add("GET", r"/orders$", {"meta": {"code": 200}, "data": [
                 {"order_id": 777, "date_ordered": "2026-11-20T10:00:00.000Z",
                  "date_status_changed": "2026-11-22T11:00:00.000Z"}]})
             .add("GET", r"/orders/777$", {"meta": {"code": 200}, "data": {
                 "order_id": 777, "date_ordered": "2026-11-20T10:00:00.000Z", "status": "PAID",
                 "buyer_name": "brickfan", "payment": {"method": "PayPal", "date_paid": "2026-11-22T10:30:00.000Z"},
                 "shipping": {"method": "Mondial Relay"},
                 "cost": {"currency_code": "EUR", "subtotal": "2.5000", "shipping": "4.0000", "grand_total": "6.5000"}}})
             .add("GET", r"/orders/777/items$", {"meta": {"code": 200}, "data": [
                 [{"inventory_id": 502, "item": {"no": "3001", "type": "PART", "name": "Brick 2 x 4"},
                   "color_id": 11, "quantity": 30, "new_or_used": "U", "unit_price_final": "0.0500"}],
                 [{"inventory_id": 502, "item": {"no": "3001", "type": "PART", "name": "Brick 2 x 4"},
                   "color_id": 11, "quantity": 20, "new_or_used": "U", "unit_price_final": "0.0500"}]]}))
    bl_channel.order_cursor = ""  # (in real life the status-change date moves past the cursor)
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=later))
    order.refresh_from_db()
    assert sorted(order.lines.values_list("batch", "quantity")) == [(1, 30), (2, 20)]
    assert order.grand_total == Decimal("6.5")
    assert sorted(p.amount for p in Payment.objects.filter(order=order)) == [Decimal(1), Decimal("5.5")]
    assert order.payment_state == "paid"


def test_old_order_with_two_batches_is_not_duplicated_on_full_reimport(bl_channel, stock):
    from apps.sales.models import OrderLine

    two = (FakeSession()
           .add("GET", r"/orders$", {"meta": {"code": 200}, "data": [
               {"order_id": 778, "date_ordered": "2026-11-20T10:00:00.000Z",
                "date_status_changed": "2026-11-20T11:00:00.000Z"}]})
           .add("GET", r"/orders/778$", {"meta": {"code": 200}, "data": {
               "order_id": 778, "date_ordered": "2026-11-20T10:00:00.000Z", "status": "PAID", "buyer_name": "x",
               "payment": {"method": "PayPal", "date_paid": "2026-11-20T10:30:00.000Z"}, "shipping": {},
               "cost": {"currency_code": "EUR", "subtotal": "2.5", "grand_total": "2.5"}}})
           .add("GET", r"/orders/778/items$", {"meta": {"code": 200}, "data": [
               [{"inventory_id": 502, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 30,
                 "new_or_used": "U", "unit_price_final": "0.05"}],
               [{"inventory_id": 502, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 20,
                 "new_or_used": "U", "unit_price_final": "0.05"}]]}))
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=two))
    order = SalesOrder.objects.get()
    OrderLine.objects.filter(order=order).update(batch=1)  # as imported before batches were kept
    bl_channel.order_cursor = ""
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=two))
    assert sorted(order.lines.values_list("batch", "quantity")) == [(1, 30), (2, 20)]


def test_fix_batch_duplicates_command(bl_channel, stock):
    from io import StringIO

    from django.core.management import call_command

    from apps.sales.models import OrderLine

    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders()))
    order = SalesOrder.objects.get()
    first = order.lines.get()
    second_old = OrderLine.objects.create(order=order, lot=first.lot, quantity=20, unit_price=first.unit_price,
                                          description=first.description)  # old import: batch 2 kept as batch 1
    dup = OrderLine.objects.create(order=order, lot=first.lot, quantity=20, unit_price=first.unit_price,
                                   description=first.description, batch=2, picked_quantity=5)  # the bug
    out = StringIO()
    call_command("fix_batch_duplicates", stdout=out)
    assert "1 duplicated line(s)" in out.getvalue() and order.lines.count() == 3
    call_command("fix_batch_duplicates", "--apply", stdout=out)
    assert sorted(order.lines.values_list("id", "batch", "quantity", "picked_quantity")) == [
        (first.id, 1, 30, 0), (second_old.id, 2, 20, 5)]
    assert not OrderLine.objects.filter(pk=dup.pk).exists()
    call_command("fix_batch_duplicates", stdout=out)
    assert "No duplicated lines found." in out.getvalue()


def test_bricklink_messages_feedback_and_remarks_are_kept_once(bl_channel, stock):
    def session():
        s = bl_orders()
        s.add("GET", r"/orders/777/messages$", {"meta": {"code": 200}, "data": [
            {"subject": "Packing", "body": "Please &amp; pack each batch in a separate bag", "from": "brickfan",
             "to": "behobby", "dateSent": "2026-11-20T12:00:00.000Z"},
            {"subject": "Shipped", "body": "On its way", "from": "behobby", "to": "brickfan",
             "dateSent": "2026-11-21T09:00:00.000Z"}]})
        s.add("GET", r"/orders/777/feedback$", {"meta": {"code": 200}, "data": [
            {"from": "brickfan", "to": "behobby", "rating": 0, "comment": "Great seller",
             "date_rated": "2026-11-25T08:00:00.000Z"}]})
        return s
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=session()))
    bl_channel.order_cursor = ""
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=session()))
    order = SalesOrder.objects.get()
    kinds = [(m.kind, m.author) for m in order.messages.all()]
    assert kinds == [("buyer", "brickfan"), ("seller", "behobby"), ("feedback", "brickfan")]
    assert order.messages.get(kind="feedback").subject == "Feedback: Praise"
    assert order.notes_for_picking() == []  # platform messages are shown on the order, not while picking


def test_woo_customer_note_is_kept(woo_channel, stock):
    import_orders(woo_channel, WooCommerceAdapter(woo_channel, session=FakeSession().add(
        "GET", r"/orders$", [WOO_ORDER | {"customer_note": "Separate bags please"}])))
    order = SalesOrder.objects.get()
    assert order.buyer_note == "Separate bags please"
    assert order.notes_for_picking() == []  # only internal notes show while picking


def test_history_import_brings_old_and_filed_orders_without_touching_stock(bl_channel, stock):
    from apps.sales.order_import import import_history

    bl_channel.mode = Channel.Mode.LIVE
    bl_channel.save()
    Listing.objects.create(lot=stock["part"], channel=bl_channel, external_id="502")
    session = bl_orders(status="COMPLETED").add(
        "GET", r"/orders$", lambda call: {"meta": {"code": 200}, "data": [
            {"order_id": 777 if call["query"].get("filed") == "true" else 778, "date_ordered": "2026-01-02T10:00:00Z"}]})
    session.add("GET", r"/orders/778$", {"meta": {"code": 500, "message": "gone"}})
    result = import_history(bl_channel, BrickLinkAdapter(bl_channel, session=session), limit=10)
    assert (result.on_platform, result.imported, result.left) == (2, 1, 0) and len(result.failed) == 1
    order = SalesOrder.objects.get()
    assert order.status == "completed" and order.lines.count() == 1
    assert stock["part"].quantity == 100 and not OrderLineCost.objects.exists()  # history never takes stock
    assert not any("/messages" in c["path"] or "/feedback" in c["path"] for c in session.calls)
    again = import_history(bl_channel, BrickLinkAdapter(bl_channel, session=session), limit=10)
    assert again.already_here == 1 and again.imported == 0  # only the missing ones, every run


def test_history_import_marks_purged_orders_and_closes_old_open_ones(bl_channel, stock):
    from apps.sales.order_import import import_history

    old = SalesOrder.objects.create(number=1, channel=bl_channel, channel_order_ref="555", status="cancelled",
                                    ordered_at=timezone.now())
    session = bl_orders(status="PAID").add(
        "GET", r"/orders$", lambda call: {"meta": {"code": 200}, "data": [
            {"order_id": 555, "status": "PURGED", "date_ordered": "2025-01-02T10:00:00Z"},
            {"order_id": 777, "status": "PAID", "date_ordered": "2026-01-02T10:00:00Z"}]})
    session.add("GET", r"/orders/777$", {"meta": {"code": 200}, "data": {
        "order_id": 777, "date_ordered": "2026-01-02T10:00:00.000Z", "status": "PAID", "buyer_name": "brickfan",
        "cost": {"currency_code": "EUR", "subtotal": "1.5000", "grand_total": "1.5000"}}})
    result = import_history(bl_channel, BrickLinkAdapter(bl_channel, session=session), limit=10)
    old.refresh_from_db()
    assert result.purged == 1 and old.status == "purged"
    new = SalesOrder.objects.get(channel_order_ref="777")
    assert new.status == "completed" and new.archived_at is None  # still "paid" on BrickLink after 11 months


def test_history_import_keeps_purged_orders_without_details(bl_channel, stock):
    from apps.sales.order_import import import_history

    session = FakeSession().add("GET", r"/orders$", lambda call: {"meta": {"code": 200}, "data": [
        {"order_id": 444, "status": "PURGED", "date_ordered": "2024-03-02T10:00:00Z", "buyer_name": "oldfan",
         "cost": {"currency_code": "EUR", "subtotal": "12.0000", "grand_total": "16.5000"}}]
        if call["query"].get("filed") == "true" else []})
    session.add("GET", r"/orders/444$", {"meta": {"code": 404, "message": "not found"}})
    result = import_history(bl_channel, BrickLinkAdapter(bl_channel, session=session), limit=10)
    assert result.imported == 1 and not result.failed
    order = SalesOrder.objects.get(channel_order_ref="444")
    assert order.status == "purged" and order.grand_total == Decimal("16.50") and not order.lines.exists()


def test_purge_on_bricklink_keeps_everything_we_have(bl_channel, stock):
    import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=bl_orders(status="COMPLETED")))
    order = SalesOrder.objects.get()
    lines, total = order.lines.count(), order.grand_total
    assert lines and total
    bl_channel.order_cursor = ""
    purged = FakeSession().add("GET", r"/orders$", {"meta": {"code": 200}, "data": [
        {"order_id": 777, "status": "PURGED", "date_ordered": "2026-11-20T10:00:00.000Z",
         "date_status_changed": "2027-05-20T10:00:00.000Z", "cost": {"currency_code": "EUR", "grand_total": "0"}}]})
    result = import_orders(bl_channel, BrickLinkAdapter(bl_channel, session=purged))
    order.refresh_from_db()
    assert result.updated == 1 and order.status == "purged"
    assert order.lines.count() == lines and order.grand_total == total  # details kept
    assert not any("/orders/777" in c["path"] for c in purged.calls)  # no calls for details that are gone
