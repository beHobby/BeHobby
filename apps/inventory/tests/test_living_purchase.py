"""A purchase that arrives in receipts: details editable any time, each receipt in stock on its own."""

from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.inventory.models import CostAdjustment, InventorySettings, Lot, StockBatch
from apps.purchasing.models import Purchase
from apps.purchasing.posting import post_receipt
from apps.purchasing.tests.test_brickstore import BSX

PART_ONLY = BSX.split(b"<Item><ItemID>10300-1")[0] + b"</Inventory></BrickStoreXML>"
SET_ONLY = BSX.replace(BSX[BSX.index(b"<Item><ItemID>3001"):BSX.index(b"<Item><ItemID>10300-1")], b"")


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def _start(staff, **extra):
    data = {"supplier": "Brick fair", "supplier_order_no": "BL-123", "invoice_no": "F-9", **extra}
    staff.post(reverse("inventory:add"), data)
    purchase = Purchase.objects.get()
    return purchase, reverse("inventory:purchase", args=[purchase.pk])


def test_start_empty_then_add_receipts_and_put_them_in_stock_one_by_one(staff, db):
    purchase, url = _start(staff)
    assert (purchase.supplier_order_no, purchase.invoice_no, purchase.lines.count()) == ("BL-123", "F-9", 0)
    assert staff.get(url).status_code == 200
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("a.bsx", PART_ONLY)})
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("b.bsx", SET_ONLY)})
    assert sorted(purchase.lines.values_list("receipt_no", flat=True)) == [1, 2]
    page = staff.get(url)
    assert [r["no"] for r in page.context["receipts"]] == [1, 2]

    staff.post(url, {"action": "post:1", "description": "Fair", "line": []})
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.PARTIAL and Lot.objects.count() == 1
    assert purchase.description == "Fair"

    staff.post(url, {"action": "post:2", "description": "Fair", "line": []})
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.POSTED and Lot.objects.count() == 2


def test_late_delivery_reopens_a_purchase_in_stock(staff, db):
    purchase, url = _start(staff)
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("a.bsx", PART_ONLY)})
    staff.post(url, {"action": "post:1"})
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("b.bsx", SET_ONLY)})
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.PARTIAL
    staff.post(url, {"action": "delete"})
    assert Purchase.objects.exists()  # part is in stock: can't be deleted
    staff.post(url, {"action": "dropreceipt:2"})
    assert list(purchase.lines.values_list("receipt_no", flat=True)) == [1]


def test_invoice_is_spread_over_what_is_left_for_later_receipts(db):
    from apps.purchasing.brickstore import (
        add_receipt,
        draft_purchase_from_bsx,
        parse_bsx,
    )

    no_cost = lambda data: data.replace(b"<Cost>0.02</Cost>", b"").replace(b"<Cost>120</Cost>", b"")
    purchase = draft_purchase_from_bsx(parse_bsx(PART_ONLY), invoice_total=Decimal("250.00"))  # part costs 0.02
    add_receipt(purchase, parse_bsx(no_cost(SET_ONLY)))
    post_receipt(purchase, 1)
    post_receipt(purchase, 2)  # the sets get what is left: 250 - 50 x 0.02 = 249
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.POSTED
    total = sum(b.unit_cost * b.quantity_received for b in StockBatch.objects.filter(purchase_line__purchase=purchase))
    assert abs(total - Decimal(250)) < Decimal("0.01")
    assert StockBatch.objects.get(lot__item__number="10300-1").unit_cost == Decimal("124.5")


def test_new_invoice_total_after_stock_needs_a_reason_and_is_logged(staff, db):
    purchase, url = _start(staff, invoice_total="")
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("a.bsx", BSX)})
    staff.post(url, {"action": "post:1"})  # costs from the file: 50 x 0.02 + 2 x 120 = 241
    base = {"action": "save", "supplier": "Brick fair", "invoice_no": "F-10", "invoice_total": "300"}
    page = staff.post(url, base)  # costs in stock would change: a preview, nothing saved yet
    assert page.status_code == 200 and len(page.context["changes"]) == 2
    purchase.refresh_from_db()
    assert purchase.invoice_no == "" and purchase.invoice_total is None
    staff.post(url, {**base, "change_reason": "Shipping was on a second invoice"})
    purchase.refresh_from_db()
    assert purchase.invoice_total == Decimal(300) and purchase.invoice_no == "F-10"
    assert CostAdjustment.objects.filter(reason="Shipping was on a second invoice").count() == 2
    total = sum(b.unit_cost * b.quantity_received for b in StockBatch.objects.filter(purchase_line__purchase=purchase))
    assert abs(total - Decimal(300)) < Decimal("0.01")


def test_stockroom_until_publish(staff, db):
    settings = InventorySettings.current()
    settings.new_lots_listed = False
    settings.save()
    _, url = _start(staff)
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("a.bsx", BSX)})
    staff.post(url, {"action": "post:1"})
    assert not Lot.objects.filter(is_listed=True).exists()
    assert staff.get(url).context["receipts"][0]["stockroom"] == 2
    staff.post(url, {"action": "publish:1"})
    assert Lot.objects.filter(is_listed=True).count() == 2
    assert staff.get(url).context["receipts"][0]["stockroom"] == 0


def test_purchase_line_columns_are_chosen_per_user_and_hidden_fields_keep_their_value(staff, db):
    from apps.inventory import columns

    purchase, url = _start(staff)
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("a.bsx", PART_ONLY)})
    line = purchase.lines.get()
    line.sell_price, line.location_code = Decimal("0.25"), "A12"
    line.save()
    page = staff.get(url)
    assert [c.key for c in page.context["receipts"][0]["columns"]] == columns.PURCHASE_DEFAULT
    assert 'id="opencols"' in page.content.decode()

    resp = staff.post(reverse("inventory:columns"), {"kind": "purchase", "col": ["qty", "item", "have", "value"],
                                                     "next": url})
    assert resp.url == url
    page = staff.get(url)
    assert [c.key for c in page.context["receipts"][0]["columns"]] == ["qty", "item", "have", "value", "goes"]
    html = page.content.decode()
    assert "Line value <span" in html and "Paid per piece <span" not in html
    assert f'type="hidden" name="p{line.pk}" value="0.25"' in html and f'name="l{line.pk}" value="A12"' in html
    from apps.sales.picker import settings_for
    assert settings_for(page.wsgi_request.user).inventory_columns == []  # the stock list keeps its own choice

    staff.post(reverse("inventory:columns"), {"kind": "purchase", "action": "reset", "next": url})
    assert [c.key for c in staff.get(url).context["receipts"][0]["columns"]] == columns.PURCHASE_DEFAULT


def test_put_away_ticks_lines_off_without_putting_them_in_stock(staff, db):
    purchase, url = _start(staff)
    staff.post(url, {"action": "receipt", "file": SimpleUploadedFile("a.bsx", BSX)})
    part, set_ = purchase.lines.order_by("id")
    page = staff.get(url)
    r = page.context["receipts"][0]
    assert {c[1] for c in r["colors"]} == {"Black", "No colour"} and r["done"] == 0
    html = page.content.decode()
    assert f'value="putaway:{part.pk}"' in html and f'id="line{part.pk}" data-section="" data-color="11"' in html

    resp = staff.post(url, {"action": f"putaway:{part.pk}", "line": [part.pk, set_.pk], f"i{part.pk}": "1",
                            f"i{set_.pk}": "1", f"l{part.pk}": "A12"})
    assert resp.url.endswith(f"#line{part.pk}")  # back where you were
    part.refresh_from_db()
    purchase.refresh_from_db()
    assert part.put_away_at is not None and part.location_code == "A12"  # the page was saved too
    assert purchase.status == Purchase.Status.DRAFT and not StockBatch.objects.exists()  # nothing in stock, nothing on sale
    page = staff.get(url)
    r = page.context["receipts"][0]
    assert (r["done"], r["checked"]) == (1, 1)
    html = page.content.decode()
    assert 'class="donen">1</span>' in html and "1 put away" in html

    resp = staff.post(url, {"action": f"unputaway:{part.pk}"}, headers={"X-Requested-With": "fetch"})  # Undo
    assert resp.json() == {"ok": True, "line": part.pk, "put_away": False}  # no reload: the page stays put
    part.refresh_from_db()
    assert part.put_away_at is None
    resp = staff.post(url, {"action": f"putaway:{set_.pk}"}, headers={"X-Requested-With": "fetch"})
    assert resp.json()["put_away"] is True


def test_add_lines_by_hand_to_a_receipt_or_as_a_new_receipt(staff, db, stock):
    from apps.catalog.models import Color

    staff.post(reverse("inventory:add"), {"supplier": "Brick fair"})
    purchase = Purchase.objects.order_by("-id").first()
    url = reverse("inventory:purchase", args=[purchase.pk])
    part = stock["part"]
    color = Color.objects.get(pk=part.color_id)
    resp = staff.post(url, {"action": "addline:new", "nlnew_type": "P", "nlnew_number": part.item.number,
                            "nlnew_color": color.name, "nlnew_cond": "N", "nlnew_qty": "12", "nlnew_paid": "0.05"})
    assert resp.url.endswith("#r1")
    line = purchase.lines.get()
    assert (line.receipt_no, line.item_id, line.color_id, line.condition, line.quantity, line.price_paid) == (
        1, part.item_id, part.color_id, "N", 12, Decimal("0.05"))
    html = staff.get(url).content.decode()
    assert 'name="nl1_number"' in html and 'value="addline:1"' in html

    resp = staff.post(url, {"action": "addline:1", "line": [line.pk], f"i{line.pk}": "1",
                            "nl1_type": "S", "nl1_number": stock["set"].item.number.split("-")[0], "nl1_qty": "2",
                            "nl1_price": "199.99"})
    added = purchase.lines.order_by("-id").first()
    assert resp.url.endswith(f"#line{added.pk}")
    assert (added.receipt_no, added.item_id, added.quantity, added.sell_price) == (1, stock["set"].item_id, 2, Decimal("199.99"))

    from django.contrib.messages import get_messages
    resp = staff.post(url, {"action": "addline:1", "nl1_type": "P", "nl1_number": part.item.number})
    assert "Choose the colour" in " ".join(str(m) for m in get_messages(resp.wsgi_request))
    assert purchase.lines.count() == 2
