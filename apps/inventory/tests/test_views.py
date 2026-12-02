from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.inventory.models import Location, Lot, LotLocation, LotPriceHistory, StockMovement
from apps.purchasing.models import Purchase
from apps.purchasing.tests.test_brickstore import BSX


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_list_shows_stock_with_totals_and_filters(staff, stock):
    LotLocation.objects.create(lot=stock["part"], location=Location.objects.create(code="A12"))
    LotLocation.objects.create(lot=stock["part"], location=Location.objects.create(code="B3"), is_primary=False)
    page = staff.get(reverse("inventory:list")).content.decode()
    assert "75367-1" in page and "3001" in page and "Inventory" in page
    # 100 parts + 3 sets; a second location must not double the part's quantity
    resp = staff.get(reverse("inventory:list"), {"sort": "location"})
    assert resp.context["totals"].units == 103
    assert {lot.pk: lot.qty for lot in resp.context["rows"]} == {stock["part"].pk: 100, stock["set"].pk: 3}
    assert resp.context["totals"].cost_value == Decimal("300") + 640 + 2
    for q, expected in [("3001 black", {stock["part"].pk}), ("P3001", {stock["part"].pk}), ("a12", {stock["part"].pk}),
                        ("venator", {stock["set"].pk})]:
        rows = staff.get(reverse("inventory:list"), {"q": q}).context["rows"]
        assert {lot.pk for lot in rows} == expected, q
    assert [lot.pk for lot in staff.get(reverse("inventory:list"), {"type": "S"}).context["rows"]] == [stock["set"].pk]
    assert [lot.pk for lot in staff.get(reverse("inventory:list"), {"location": "B"}).context["rows"]] == [stock["part"].pk]


def test_sold_out_filter(staff, stock):
    stock["part"].batches.update(quantity_remaining=0)
    assert [lot.pk for lot in staff.get(reverse("inventory:list")).context["rows"]] == [stock["set"].pk]
    assert [lot.pk for lot in staff.get(reverse("inventory:list"), {"stock": "out"}).context["rows"]] == [stock["part"].pk]


def test_lot_page_edits_price_locations_and_quantity(staff, stock):
    lot = stock["set"]
    url = reverse("inventory:lot", args=[lot.pk])
    page = staff.get(url)
    assert page.status_code == 200 and page.context["avg_cost"] == Decimal("940") / 3
    staff.post(url, {"action": "save", "price": "479,99", "locations": "S1, S2", "comments": "Box dented",
                     "is_listed": "1"})
    lot.refresh_from_db()
    assert (lot.price, lot.comments, lot.is_listed) == (Decimal("479.99"), "Box dented", True)
    assert LotPriceHistory.objects.get(lot=lot).old_price == Decimal("499.99")
    assert list(LotLocation.objects.filter(lot=lot).order_by("-is_primary").values_list("location__code", flat=True)) == ["S1", "S2"]
    staff.post(url, {"action": "save", "price": "479.99", "locations": "S2"})
    assert list(LotLocation.objects.filter(lot=lot).values_list("location__code", "is_primary")) == [("S2", True)]
    assert not Lot.objects.get(pk=lot.pk).is_listed  # unticked = stockroom
    staff.post(url, {"action": "quantity", "quantity": "2", "reason": "Damaged"})
    assert lot.quantity == 2
    m = StockMovement.objects.get(lot=lot, kind="correction")
    assert (m.quantity, m.reason, m.unit_cost) == (-1, "Damaged", Decimal("300"))  # oldest batch first


def test_add_stock_review_and_post(staff, stock):
    resp = staff.post(reverse("inventory:add"), {
        "file": SimpleUploadedFile("lot.bsx", BSX), "supplier": "Brick fair", "purchase_date": "2026-12-01"})
    purchase = Purchase.objects.get(status=Purchase.Status.DRAFT)
    assert resp.url == reverse("inventory:purchase", args=[purchase.pk])
    page = staff.get(resp.url)
    assert page.context["new_lots"] == 1 and page.context["no_cost"] == 0
    part_line, set_line = page.context["lines"]
    assert part_line.lot == stock["part"] and set_line.lot is None
    # change the set's cost and price, leave the part out, then put in stock
    data = {"action": "post", "supplier": "Brick fair", "purchase_date": "2026-12-01", "invoice_total": "",
            "line": [part_line.pk, set_line.pk], f"i{set_line.pk}": "1",
            f"c{part_line.pk}": "0.02", f"p{part_line.pk}": "", f"l{part_line.pk}": "A12",
            f"c{set_line.pk}": "110", f"p{set_line.pk}": "159.99", f"l{set_line.pk}": "SET-3"}
    staff.post(resp.url, data)
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.POSTED
    new_set = Lot.objects.get(item__number="10300-1")
    assert (new_set.quantity, new_set.price) == (2, Decimal("159.99"))
    assert new_set.batches.get().unit_cost == Decimal("110")
    assert stock["part"].quantity == 100  # excluded line did not go in stock
    assert staff.get(resp.url).status_code == 200  # posted purchase still opens, read-only


def test_draft_with_problems_stays_draft_and_can_be_deleted(staff, db):
    data = BSX.replace(b"<Cost>0.02</Cost>", b"")
    staff.post(reverse("inventory:add"), {"file": SimpleUploadedFile("lot.bsx", data)})
    purchase = Purchase.objects.get()
    url = reverse("inventory:purchase", args=[purchase.pk])
    assert staff.get(url).context["no_cost"] == 1
    staff.post(url, {"action": "post"})
    purchase.refresh_from_db()
    assert purchase.status == Purchase.Status.DRAFT and not Lot.objects.exists()
    staff.post(url, {"action": "delete"})
    assert not Purchase.objects.exists()


def test_bad_file_shows_error(staff, db):
    resp = staff.post(reverse("inventory:add"), {"file": SimpleUploadedFile("x.bsx", b"nope")})
    assert resp.status_code == 200 and "Not a BrickStore file" in resp.content.decode()


def test_purchases_list(staff, stock):
    page = staff.get(reverse("inventory:purchases"), {"tab": "posted"})
    assert page.status_code == 200 and len(page.context["page"]) == 1
    assert staff.get(reverse("inventory:purchases"), {"q": "#1", "tab": "all"}).context["page"].paginator.count == 1
