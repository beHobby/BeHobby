"""Part-outs: sets from several purchases (each with its own cost) taken apart at once; sets put aside to part out."""

from decimal import Decimal

import pytest
from django.urls import reverse

from apps.catalog.models import CatalogItem, Color
from apps.inventory.models import Lot, StockBatch, StockMovement
from apps.purchasing import part_out
from apps.purchasing.brickstore import BsxRow, draft_purchase_from_bsx
from apps.purchasing.models import PartOutSource, Purchase
from apps.purchasing.posting import post_receipt

SUBSETS = [  # BrickLink /items/SET/10365-1/subsets, trimmed
    {"match_no": 0, "entries": [{"item": {"no": "3001", "type": "PART", "name": "Brick 2 x 4"}, "color_id": 11,
                                 "quantity": 10, "extra_quantity": 0, "is_alternate": False, "is_counterpart": False}]},
    {"match_no": 0, "entries": [{"item": {"no": "3023", "type": "PART", "name": "Plate 1 x 2"}, "color_id": 5,
                                 "quantity": 4, "extra_quantity": 1, "is_alternate": False, "is_counterpart": False}]},
    {"match_no": 0, "entries": [{"item": {"no": "sw0001a", "type": "MINIFIG", "name": "Luke"}, "color_id": 0,
                                 "quantity": 1, "extra_quantity": 0, "is_alternate": False, "is_counterpart": False}]},
    {"match_no": 1, "entries": [{"item": {"no": "3024", "type": "PART", "name": "Alt plate"}, "color_id": 5,
                                 "quantity": 2, "extra_quantity": 0, "is_alternate": True, "is_counterpart": False}]},
]


def _set_row(qty, cost, price="300"):
    return BsxRow(item_type="S", number="10365-1", name="Café", color_id=0, color_name="", quantity=qty,
                  price=Decimal(price), cost=Decimal(cost), condition="N", completeness="S", location="", comments="")


@pytest.fixture
def setup(db):
    for pk, name in ((0, "(Not Applicable)"), (11, "Black"), (5, "Red")):
        Color.objects.get_or_create(id=pk, defaults={"name": name})
    amazon_de = draft_purchase_from_bsx([_set_row(2, "180")], supplier_name="Amazon.de")
    amazon_nl = draft_purchase_from_bsx([_set_row(3, "200")], supplier_name="Amazon.nl")
    bol = draft_purchase_from_bsx([_set_row(3, "190")], supplier_name="Bol.com")
    post_receipt(amazon_de, None)
    post_receipt(amazon_nl, None)
    part_out.store(CatalogItem.objects.get(item_type="S", number="10365-1"), SUBSETS)
    return amazon_de, amazon_nl, bol


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_inventory_is_kept_and_multiplied(setup):
    item = CatalogItem.objects.get(number="10365-1")
    found = {(i.number, c): q for (i, c), q in part_out.parts({item: 8}).items()}
    assert found == {("3001", 11): 80, ("3023", 5): 40, ("sw0001a", 0): 8}  # 4 + 1 spare, alternate left out
    found = {(i.number, c): q for (i, c), q in part_out.parts({item: 1}, extras=False).items()}
    assert found[("3023", 5)] == 4


def test_eight_sets_from_three_shops_in_one_part_out(setup, staff):
    amazon_de, amazon_nl, bol = setup
    batches = {b.purchase_line.purchase_id: b for b in StockBatch.objects.filter(lot__item__number="10365-1")}
    line = bol.lines.get()
    page = staff.post(reverse("inventory:part_out"), {
        f"b{batches[amazon_de.pk].pk}": "2", f"b{batches[amazon_nl.pk].pk}": "3", f"l{line.pk}": "3",
        "default_condition": "N", "figs": "whole", "extras": "1"})
    assert page.status_code == 302
    po = Purchase.objects.filter(part_out_sources__isnull=False).distinct().get()
    assert po.invoice_total == Decimal(2 * 180 + 3 * 200 + 3 * 190)  # each set at its own cost
    assert sum(s.quantity for s in po.part_out_sources.all()) == 8
    sets = Lot.objects.get(item__number="10365-1", for_part_out=False)
    assert sets.quantity == 0  # the waiting Bol.com sets went in and out again
    assert StockMovement.objects.filter(kind=StockMovement.Kind.PART_OUT).count() == 3
    parts = {(l.item.number, l.color_id): l for l in po.lines.all()}
    assert parts[("3001", 11)].quantity == 80 and parts[("3001", 11)].condition == "N"
    assert "Bol.com" in po.notes and "Amazon.de" in po.notes

    # Deleting the part-out before any part is in stock puts the sets back
    staff.post(reverse("inventory:purchase", args=[po.pk]), {"action": "delete"})
    assert not Purchase.objects.filter(pk=po.pk).exists() and not PartOutSource.objects.exists()
    sets.refresh_from_db()
    assert sets.quantity == 8


def test_sets_bought_to_part_out_wait_in_their_own_lot(setup):
    _, _, bol = setup
    line = bol.lines.get()
    line.for_part_out = True
    line.save()
    post_receipt(bol, None)
    lot = StockBatch.objects.get(purchase_line=line).lot
    assert lot.for_part_out and not lot.is_listed
    sale = Lot.objects.get(item__number="10365-1", for_part_out=False)
    assert sale.quantity == 5 and sale.pk != lot.pk  # the 5 others stay for sale


def test_sets_for_sale_can_be_put_aside_and_back(setup, staff):
    sale = Lot.objects.get(item__number="10365-1")
    staff.post(reverse("inventory:lot", args=[sale.pk]), {"action": "aside", "quantity": "3", "tab": "stock"})
    aside = Lot.objects.get(item__number="10365-1", for_part_out=True)
    assert (sale.quantity, aside.quantity, aside.is_listed) == (2, 3, False)
    moved = sorted((b.unit_cost, b.quantity_remaining) for b in aside.batches.all())
    assert moved == [(Decimal(180), 2), (Decimal(200), 1)]  # oldest first, each keeps its cost
    b = aside.batches.get(unit_cost=180)
    assert part_out.origin_line(b).purchase.supplier.name == "Amazon.de"
    staff.post(reverse("inventory:lot", args=[aside.pk]), {"action": "back", "quantity": "1", "tab": "stock"})
    assert (sale.quantity, aside.quantity) == (3, 2)


def test_the_page_lists_sets_and_preselects(setup, staff):
    batch = StockBatch.objects.filter(lot__item__number="10365-1").first()
    page = staff.get(reverse("inventory:part_out") + f"?batch={batch.pk}")
    assert page.status_code == 200 and batch.pk in page.context["picked_batch"]
    assert len(page.context["batches"]) == 2 and len(page.context["lines"]) == 1


def test_the_stock_list_tells_the_two_stockrooms_apart(setup, staff):
    _, _, bol = setup
    line = bol.lines.get()
    line.for_part_out = True
    line.save()
    post_receipt(bol, None)
    page = staff.get(reverse("inventory:list") + "?listed=partout")
    assert [l.for_part_out for l in page.context["page"].object_list] == [True]
    assert b"Part-out stock" in page.content and b"not for sale" in page.content
    page = staff.get(reverse("inventory:list") + "?listed=stockroom")
    assert not any(l.for_part_out for l in page.context["page"].object_list)
