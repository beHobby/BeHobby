from decimal import Decimal

import pytest

from apps.inventory.models import Lot, LotLocation, StockBatch, StockMovement
from apps.purchasing.brickstore import BrickStoreError, draft_purchase_from_bsx, parse_bsx
from apps.purchasing.models import Purchase
from apps.purchasing.posting import PostingError, post_purchase

BSX = b"""<?xml version="1.0" encoding="UTF-8"?>
<BrickStoreXML>
 <Inventory>
  <Item><ItemID>3001</ItemID><ItemTypeID>P</ItemTypeID><ColorID>11</ColorID><ItemName>Brick 2 x 4</ItemName>
   <ColorName>Black</ColorName><Qty>50</Qty><Price>0.060</Price><Condition>U</Condition>
   <Remarks>A12</Remarks><Cost>0.02</Cost></Item>
  <Item><ItemID>10300-1</ItemID><ItemTypeID>S</ItemTypeID><ColorID>0</ColorID><ItemName>DeLorean</ItemName>
   <Qty>2</Qty><Price>169.99</Price><Condition>N</Condition><SubCondition>M</SubCondition>
   <Remarks>SET-3, SET-4</Remarks><Cost>120</Cost></Item>
  <Item><ItemID>3002</ItemID><ItemTypeID>P</ItemTypeID><ColorID>5</ColorID><ItemName>Brick 2 x 3</ItemName>
   <ColorName>Red</ColorName><Qty>0</Qty><Price>0.05</Price><Condition>N</Condition></Item>
 </Inventory>
</BrickStoreXML>"""


def test_parse_reads_rows_and_skips_empty_ones():
    rows = parse_bsx(BSX)
    assert [(r.item_type, r.number, r.color_id, r.quantity, r.condition, r.completeness, r.location) for r in rows] == [
        ("P", "3001", 11, 50, "U", "", "A12"), ("S", "10300-1", 0, 2, "N", "S", "SET-3, SET-4")]
    assert rows[0].cost == Decimal("0.02") and rows[1].price == Decimal("169.99")


def test_parse_rejects_other_files():
    with pytest.raises(BrickStoreError):
        parse_bsx(b"not xml")


def test_post_adds_batches_to_existing_lot_and_creates_new_lots(stock):
    purchase = draft_purchase_from_bsx(parse_bsx(BSX), supplier_name="Brick fair", description="test")
    assert purchase.status == Purchase.Status.DRAFT and not StockBatch.objects.filter(purchase_line__purchase=purchase)
    lots = post_purchase(purchase)
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.POSTED
    part = stock["part"]  # 3001 black used already in stock: joins that lot, keeps its price
    assert part in lots and part.quantity == 150
    part.refresh_from_db()
    assert part.price == Decimal("0.0500")
    new_set = Lot.objects.get(item__number="10300-1")
    assert (new_set.quantity, new_set.price, new_set.completeness, new_set.managed_by) == (
        2, Decimal("169.99"), "S", Lot.ManagedBy.OWN)
    assert sorted(LotLocation.objects.filter(lot=new_set).values_list("location__code", flat=True)) == [
        "SET-3", "SET-4"]
    assert StockMovement.objects.filter(kind="receipt", reference=f"purchase:{purchase.number}").count() == 2
    with pytest.raises(PostingError):
        post_purchase(purchase)  # only once


def test_invoice_total_is_spread_by_price_when_file_has_no_cost(db):
    data = BSX.replace(b"<Cost>0.02</Cost>", b"").replace(b"<Cost>120</Cost>", b"")
    purchase = draft_purchase_from_bsx(parse_bsx(data), invoice_total=Decimal("250.00"))
    post_purchase(purchase)
    lines = list(purchase.lines.order_by("id"))
    # unit costs have 4 decimals: the total may be off by at most half a ten-thousandth per piece
    assert abs(sum(l.unit_cost * l.quantity for l in lines) - Decimal("250")) <= Decimal("0.00005") * 52
    assert lines[1].unit_cost > lines[0].unit_cost


def test_without_cost_or_invoice_posting_is_refused(db):
    data = BSX.replace(b"<Cost>0.02</Cost>", b"")
    purchase = draft_purchase_from_bsx(parse_bsx(data))
    with pytest.raises(PostingError, match="No cost"):
        post_purchase(purchase)
    assert not Lot.objects.exists()


def test_admin_upload_creates_draft(client, db):
    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile

    client.force_login(get_user_model().objects.create_superuser("yves", "y@example.org", "pw"))
    assert client.get("/admin/purchasing/purchase/import-brickstore/").status_code == 200
    assert b"Add stock from BrickStore" in client.get("/admin/purchasing/purchase/").content
    response = client.post("/admin/purchasing/purchase/import-brickstore/", {
        "file": SimpleUploadedFile("fair.bsx", BSX), "supplier": "Brick fair", "purchase_date": "2026-11-30",
    })
    purchase = Purchase.objects.get()
    assert response.status_code == 302 and purchase.lines.count() == 2 and purchase.supplier.name == "Brick fair"
    assert client.get(f"/admin/purchasing/purchase/{purchase.pk}/change/").status_code == 200
