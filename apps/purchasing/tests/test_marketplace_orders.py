"""A purchase from an order you bought on BrickLink, fetched by its number."""

from decimal import Decimal

import pytest
from django.urls import reverse

from apps.catalog.models import CatalogItem, Color
from apps.channels.tests.fakes import FakeSession
from apps.purchasing import marketplace_orders as mo
from apps.purchasing.models import Purchase, PurchaseCost

DETAIL = {"meta": {"code": 200}, "data": {
    "order_id": 2881734, "date_ordered": "2026-11-28T10:00:00.000Z", "seller_name": "brickfan_uk",
    "buyer_name": "behobby", "status": "SHIPPED",
    "cost": {"currency_code": "GBP", "subtotal": "40.00", "grand_total": "52.50", "shipping": "9.50",
             "insurance": "1.00", "etc1": "2.00", "etc2": "0", "coupon": "0"},
    "payment": {}, "shipping": {}}}
ITEMS = {"meta": {"code": 200}, "data": [[
    {"inventory_id": 1, "item": {"no": "3001", "type": "PART", "name": "Brick 2 x 4"}, "color_id": 11,
     "quantity": 100, "new_or_used": "U", "unit_price_final": "0.1000"},
    {"inventory_id": 2, "item": {"no": "75367-1", "type": "SET", "name": "Venator"}, "color_id": 0,
     "quantity": 1, "new_or_used": "N", "completeness": "S", "unit_price_final": "30.0000"},
]]}


@pytest.fixture
def catalog(db):
    Color.objects.get_or_create(id=0, defaults={"name": "(Not Applicable)"})
    Color.objects.get_or_create(id=11, defaults={"name": "Black"})
    CatalogItem.objects.create(item_type="P", number="3001", name="Brick 2 x 4")
    CatalogItem.objects.create(item_type="S", number="75367-1", name="Venator")


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def _session():
    return FakeSession().add("GET", r"/orders/2881734$", DETAIL).add("GET", r"/orders/2881734/items$", ITEMS)


def test_fetch_a_bought_bricklink_order(bl_channel, catalog):
    order, seller = mo.fetch("bricklink", "#2881734", session=_session())
    assert seller == "brickfan_uk" and order.currency == "GBP" and len(order.lines) == 2
    rows = mo.sheet_rows(order)
    assert rows[0].values["paid"] == "0.1000" and rows[1].values["completeness"] == "S"


def test_add_stock_from_an_order_fills_the_purchase(staff, bl_channel, catalog, monkeypatch):
    real = mo.fetch
    monkeypatch.setattr(mo, "fetch", lambda kind, ref, session=None: real(kind, ref, session=_session()))
    response = staff.post(reverse("inventory:add"), {"order_kind": "bricklink", "order_ref": "2881734"})
    assert response.status_code == 302
    p = Purchase.objects.get()
    assert (p.supplier.name, p.currency, p.supplier_order_no, p.invoice_total) == \
           ("brickfan_uk", "GBP", "BrickLink 2881734", Decimal("40.00"))
    assert str(p.purchase_date) == "2026-11-28"
    assert sorted(p.lines.values_list("item__number", "price_paid", "receipt_no")) == \
           [("3001", Decimal("0.1"), 1), ("75367-1", Decimal(30), 1)]
    assert sorted(PurchaseCost.objects.values_list("description", "amount", "receipt_no")) == [
        ("Extra charges (BrickLink 2881734)", Decimal(2), 1), ("Insurance (BrickLink 2881734)", Decimal(1), 1),
        ("Shipping (BrickLink 2881734)", Decimal("9.5"), 1)]
    with pytest.raises(mo.OrderImportError, match="already in purchase #1"):
        mo.fetch("bricklink", "2881734", session=_session())


def test_a_sold_order_is_refused(bl_channel, db):
    from datetime import datetime, timezone

    from apps.sales.models import SalesOrder

    SalesOrder.objects.create(channel=bl_channel, channel_order_ref="555", number=1, ordered_at=datetime.now(timezone.utc))
    with pytest.raises(mo.OrderImportError, match="sold"):
        mo.fetch("bricklink", "555")


def test_order_in_another_currency_than_the_purchase(staff, bl_channel, catalog, monkeypatch):
    real = mo.fetch
    monkeypatch.setattr(mo, "fetch", lambda kind, ref, session=None: real(kind, ref, session=_session()))
    staff.post(reverse("inventory:add"), {"supplier": "Fair"})
    p = Purchase.objects.get()
    url = reverse("inventory:purchase", args=[p.pk])
    staff.post(url, {"action": "order", "order_kind": "bricklink", "order_ref": "2881734"})
    assert not p.lines.exists() and not PurchaseCost.objects.exists()  # EUR purchase, GBP order: refused
