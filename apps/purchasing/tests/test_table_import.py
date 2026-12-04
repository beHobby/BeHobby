"""Purchase lines from the Excel template, a CSV or pasted rows; unmatched rows are fixed and remembered."""

from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.catalog.models import CatalogItem, Color
from apps.purchasing import table_import as ti
from apps.purchasing.models import ImportAlias, Purchase


@pytest.fixture
def catalog(db):
    Color.objects.get_or_create(id=0, defaults={"name": "(Not Applicable)"})
    Color.objects.create(id=11, name="Black")
    Color.objects.create(id=86, name="Light Bluish Gray")
    for t, n, name in [("P", "3001", "Brick 2 x 4"), ("S", "75367-1", "Venator"), ("M", "sw0001a", "Luke"),
                       ("S", "40777-1", "Christmas"), ("P", "3023", "Plate 1 x 2")]:
        CatalogItem.objects.create(item_type=t, number=n, name=name)


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def _rows(text, condition="U"):
    return ti.match(ti.rows_from_table(ti.read_text(text)), condition)


def test_pasted_rows_with_a_header_any_order_and_comma_decimals(catalog):
    rows = _rows("Qty\tItem no.\tKleur\tStaat\tAankoopprijs\tBin\n50\t3001\tBlack\tgebruikt\t0,02\tA12\n"
                 "10\t3023\tLt Bluish Gray\tN\t€ 0,05\t\n")
    assert [r.problems for r in rows] == [[], []]
    a, b = (r.row for r in rows)
    assert (a.item_type, a.number, a.color_id, a.condition, a.quantity, a.cost, a.location) == \
           ("P", "3001", 11, "U", 50, Decimal("0.02"), "A12")
    assert (b.color_id, b.condition, b.cost) == (86, "N", Decimal("0.05"))


def test_rows_without_a_header_follow_the_template(catalog):
    rows = _rows("3001\tBlack\tU\t\t50\t0.02\t0.09\tA12\nS40777\t\tN\tS\t1\t12\t19.99\t\n", condition="N")
    assert [r.problems for r in rows] == [[], []]
    assert rows[1].row.number == "40777-1" and rows[1].row.completeness == "S" and rows[1].row.color_id == 0


def test_semicolon_csv_and_problems_are_kept(catalog):
    rows = _rows("item;color;qty\n9999x;Black;3\n3001;Pinkish;2\n3001;Black;two\n")
    assert rows[0].item_problem and "not in the BrickLink catalogue" in rows[0].problems[0]
    assert rows[1].color_problem and "Unknown colour 'Pinkish'" in rows[1].problems
    assert rows[2].problems and rows[2].row is None


def test_template_reads_back(catalog):
    table = ti.read_table("t.xlsx", ti.template_xlsx())
    assert table[0][:3] == ["Type", "Item no.", "Colour"]
    rows = ti.match(ti.rows_from_table(table))
    assert [r.row.number for r in rows] == ["3001", "75367-1", "sw0001a"]
    assert rows[1].row.cost == Decimal(450) and rows[2].row.cost is None


def test_unknown_colour_is_fixed_on_the_check_page_and_remembered(staff, catalog):
    staff.post(reverse("inventory:add"), {"supplier": "Fair"})
    purchase = Purchase.objects.get()
    url = reverse("inventory:purchase", args=[purchase.pk])
    page = staff.post(url, {"action": "receipt", "paste": "Item\tColour\tQty\n3001\tSandgreen\t5\n3023\tBlack\t4\n"})
    assert page.status_code == 200 and page.context["bad"] == 1 and not purchase.lines.exists()
    staff.post(url, {"action": "sheetfix", "rows": page.context["rows_json"], "color0": "Black"})
    assert purchase.lines.count() == 2 and ImportAlias.objects.get().text == "sandgreen"
    staff.post(url, {"action": "receipt", "paste": "Item\tColour\tQty\n3001\tSandgreen\t1\n"})  # remembered
    assert sorted(purchase.lines.values_list("receipt_no", flat=True)) == [1, 1, 2]


def test_skipped_and_fixed_items(staff, catalog):
    staff.post(reverse("inventory:add"), {"supplier": "Fair"})
    purchase = Purchase.objects.get()
    url = reverse("inventory:purchase", args=[purchase.pk])
    page = staff.post(url, {"action": "receipt", "paste": "Item\tColour\tQty\n300l\tBlack\t5\nxx\tBlack\t1\n"})
    staff.post(url, {"action": "sheetfix", "rows": page.context["rows_json"], "item0": "P 3001", "skip1": "1"})
    assert list(purchase.lines.values_list("item__number", "quantity")) == [("3001", 5)]
    assert ImportAlias.objects.filter(kind="item", text=":300l").exists()


def test_add_stock_with_an_excel_file_and_template_download(staff, catalog):
    assert staff.get(reverse("inventory:purchase_template")).status_code == 200
    upload = SimpleUploadedFile("lines.xlsx", ti.template_xlsx())
    response = staff.post(reverse("inventory:add"), {"file": upload, "supplier": "Fair"})
    assert response.status_code == 302
    assert Purchase.objects.get().lines.count() == 3
