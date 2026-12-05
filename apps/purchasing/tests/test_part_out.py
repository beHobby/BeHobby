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
    # the spare pieces and the alternate come in their own sections, not included until ticked (Yves 5 Dec)
    sections = {(l.item.number, l.section): (l.quantity, l.included) for l in po.lines.all()}
    assert sections[("3023", "")] == (32, True) and sections[("3023", "extra")] == (8, False)
    assert sections[("3024", "alternate")] == (16, False)
    html = staff.get(reverse("inventory:purchase", args=[po.pk])).content.decode()
    assert "Extra items" in html and "Alternate items" in html and "not included until you tick them" in html
    assert html.index("Extra items") < html.index("Alternate items")

    # Deleting the part-out before any part is in stock puts the sets back
    staff.post(reverse("inventory:purchase", args=[po.pk]), {"action": "delete"})
    assert not Purchase.objects.filter(pk=po.pk).exists() and not PartOutSource.objects.exists()
    sets.refresh_from_db()
    assert sets.quantity == 8


def test_extras_merged_and_kinds_left_out(setup, staff):
    """Yves 5 Dec: each kind can be left out; extra pieces can go straight into the parts' quantities."""
    item = CatalogItem.objects.get(number="10365-1")
    found = part_out.sectioned({item: 2}, how={"extra": "merge", "alternate": "skip"})
    assert list(found) == [""]  # no Extra items, no Alternate items
    assert {(i.number, c): q for (i, c), q in found[""].items()}[("3023", 5)] == 10  # 4 + 1 spare, x2
    found = part_out.sectioned({item: 2}, how={"extra": "skip", "alternate": "section"})
    assert list(found) == ["", "alternate"]
    assert {(i.number, c): q for (i, c), q in found[""].items()}[("3023", 5)] == 8

    # the shop's choice is the default for the Part out page and for parting out a line
    from apps.inventory.models import InventorySettings

    inv = InventorySettings.current()
    inv.part_out_extras, inv.part_out_alternates = "merge", "skip"
    inv.save()
    page = staff.get(reverse("inventory:part_out")).content.decode()
    assert '<option value="merge" selected>' in page
    _, _, bol = setup
    staff.post(reverse("inventory:part_out"), {f"l{bol.lines.get().pk}": "1", "figs": "whole"})
    po = Purchase.objects.filter(part_out_sources__isnull=False).distinct().get()
    sections = {(l.item.number, l.section): l.quantity for l in po.lines.all()}
    assert sections == {("3001", ""): 10, ("3023", ""): 5, ("sw0001a", ""): 1}
    # the page's own choice wins over the setting
    staff.post(reverse("inventory:purchase", args=[po.pk]), {"action": "delete"})
    staff.post(reverse("inventory:part_out"), {f"l{bol.lines.order_by('pk').first().pk}": "1", "figs": "whole", "extras": "section",
                                               "alternates": "section"})
    po = Purchase.objects.filter(part_out_sources__isnull=False).distinct().get()
    assert {l.section for l in po.lines.all()} == {"", "extra", "alternate"}


def test_settings_save_part_out_kinds(staff, db):
    from apps.inventory.models import InventorySettings

    page = staff.get(reverse("sales:settings") + "?tab=inventory").content.decode()
    assert "Counterpart items" in page and "Add to the parts&#x27; quantities" in page
    staff.post(reverse("sales:settings"), {"action": "inventory", "part_out_counterparts": "skip",
                                           "part_out_extras": "merge", "part_out_alternates": "bogus",
                                           "safety_pct": "0", "safety_min_qty": "50", "archive_after_months": "0",
                                           "price_floor": "0"})
    inv = InventorySettings.current()
    assert (inv.part_out_counterparts, inv.part_out_extras, inv.part_out_alternates) == ("skip", "merge", "section")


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
    page = staff.get(reverse("inventory:part_out") + f"?show=all&batch={batch.pk}")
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


# --- Part-out options and prices for new parts -----------------------------------------------------------------------

FIG_SUBSETS = [{"match_no": 0, "entries": [{"item": {"no": "973", "type": "PART", "name": "Torso"}, "color_id": 11,
                                            "quantity": 1, "extra_quantity": 0, "is_alternate": False,
                                            "is_counterpart": False}]}]


def _guide(item, market, *, times=20, sold=60, stock=120, avg="0.10", color=11, condition="N"):
    from django.utils import timezone

    from apps.channels.models import MarketInfo

    now = timezone.now()
    MarketInfo.objects.create(item=item, color_id=color, condition=condition, kind="sold", market=market, fetched_at=now,
                              data={"unit_quantity": times, "total_quantity": sold, "qty_avg_price": avg,
                                    "avg_price": avg})
    MarketInfo.objects.create(item=item, color_id=color, condition=condition, kind="stock", market=market,
                              fetched_at=now, data={"unit_quantity": 10, "total_quantity": stock, "qty_avg_price": avg,
                                                    "avg_price": avg})


def test_part_out_into_and_include_options(setup):
    item = CatalogItem.objects.get(number="10365-1")
    part_out.store(CatalogItem.objects.get(number="sw0001a"), FIG_SUBSETS)
    whole = {(i.number, c) for (i, c) in part_out.parts({item: 2})}
    assert ("sw0001a", 0) in whole and ("973", 11) not in whole
    figs = {(i.number, c): q for (i, c), q in part_out.parts({item: 2}, figs="figs").items()}
    assert figs[("973", 11)] == 2 and ("sw0001a", 0) not in figs
    full = {(i.item_type, i.number, c): q for (i, c), q in part_out.parts(
        {item: 2}, alternates=True, instructions=True, box=True).items()}
    assert full[("P", "3024", 5)] == 4  # the alternate
    assert full[("I", "10365-1", 0)] == 2 and full[("O", "10365-1", 0)] == 2


def test_smart_price_steps_up_from_belgium_to_worldwide(setup):
    from apps.inventory.models import PricingFormula

    formula = PricingFormula.current()
    formula.market = "BE"
    formula.save()
    part = CatalogItem.objects.get(item_type="P", number="3001")
    assert part_out.price_for(part, 11, "N", "smart") is None  # nothing fetched: the shop fills it in
    _guide(part, "", avg="0.30", times=50)
    _guide(part, "eu", avg="0.20", times=8)
    _guide(part, "BE", avg="0.50", times=1)  # too few sales in Belgium
    eu = part_out.price_for(part, 11, "N", "smart")
    assert eu is not None and Decimal("0.15") < eu < Decimal("0.30")  # from the EU average, not Belgium's
    assert part_out.price_for(part, 11, "N", "stock_qty", decimals=3) == Decimal("0.500")
    assert part_out.price_for(part, 11, "N", "own") is None


def test_fallback_when_there_is_no_smart_price(setup):
    part = CatalogItem.objects.get(item_type="P", number="3023")
    _guide(part, "", color=5, avg="4.00", times=0, sold=0, stock=3)  # listed, never sold: no smart price
    assert part_out.price_for(part, 5, "N", "smart") is None
    assert part_out.price_for(part, 5, "N", "smart", fallback="stock_avg") == Decimal("4.00")


class FakeBL:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def _call(self, method, path, params=None, label=None):
        market = params.get("country_code") or params.get("region") or ""
        self.calls.append((path, market, params["guide_type"]))
        return self.answers.get(market, {})


def test_fetch_prices_goes_up_only_as_far_as_needed(setup, staff):
    from apps.inventory.models import PricingFormula

    formula = PricingFormula.current()
    formula.market = "BE"
    formula.save()
    po = draft_purchase_from_bsx([BsxRow(item_type="P", number="3001", name="Brick", color_id=11, color_name="Black",
                                         quantity=10, price=None, cost=None, condition="U", completeness="",
                                         location="", comments="")], supplier_name="Part-out")
    po.price_source = "smart"
    po.save()
    data = {"unit_quantity": 30, "total_quantity": 90, "qty_avg_price": "0.12", "avg_price": "0.12"}
    bl = FakeBL({"eu": data})
    assert part_out.fetch_prices(po, adapter=bl) == (1, 0)
    assert [m for _p, m, _k in bl.calls] == ["BE", "BE", "eu", "eu"]  # stopped at the EU
    assert po.lines.get().sell_price is not None


def test_fetch_prices_fetches_several_parts_together_within_the_budget(setup, staff):
    from apps.inventory.models import PricingFormula

    formula = PricingFormula.current()
    formula.market = "eu"
    formula.save()
    rows = [BsxRow(item_type="P", number="3001", name="Brick", color_id=c, color_name="", quantity=10, price=None,
                   cost=None, condition="U", completeness="", location="", comments="") for c in (1, 5, 11)]
    po = draft_purchase_from_bsx(rows, supplier_name="Part-out")
    po.price_source = "smart"
    po.save()
    data = {"unit_quantity": 30, "total_quantity": 90, "qty_avg_price": "0.12", "avg_price": "0.12"}
    bl = FakeBL({"eu": data})
    stats = {}
    assert part_out.fetch_prices(po, adapter=bl, calls=4, stats=stats) == (2, 1)  # budget: 2 guides
    assert stats["calls"] == 4
    assert part_out.fetch_prices(po, adapter=bl) == (1, 0)  # the third one next time, nothing fetched twice
    assert len(bl.calls) == 6


def test_part_out_page_saves_the_price_choices(setup, staff):
    amazon_de = setup[0]
    batch = StockBatch.objects.get(purchase_line__purchase=amazon_de)
    part_out.store(CatalogItem.objects.get(number="sw0001a"), FIG_SUBSETS)
    page = staff.post(reverse("inventory:part_out"), {
        f"b{batch.pk}": "1", "default_condition": "U", "figs": "all", "box": "1", "price_source": "sold_qty",
        "price_fallback": "stock_avg", "decimals": "3", "stockroom": "1", "lot_comments": "From 10365"}, follow=True)
    assert page.templates[0].name != "inventory/part_out.html"
    po = Purchase.objects.filter(part_out_sources__isnull=False).distinct().get()
    assert (po.price_source, po.price_fallback, po.new_lots_listed) == ("sold_qty", "stock_avg", False)
    lines = {l.item.item_type + l.item.number: l for l in po.lines.all()}
    assert "O10365-1" in lines and lines["P3001"].comments == "From 10365"
    page = staff.get(reverse("inventory:purchase", args=[po.pk]))
    assert b"Fetch BrickLink prices" in page.content


def test_sets_for_sale_only_show_with_the_switch(setup, staff):
    page = staff.get(reverse("inventory:part_out"))
    assert not page.context["batches"] and page.context["counts"]["all"] == 3  # 2 batches + the waiting Bol.com line
    page = staff.get(reverse("inventory:part_out") + "?show=all")
    assert len(page.context["batches"]) == 2
    batch = StockBatch.objects.filter(lot__item__number="10365-1").first()
    page = staff.get(reverse("inventory:part_out") + f"?batch={batch.pk}")  # picked from its lot page
    assert [b.pk for b in page.context["batches"]] == [batch.pk]


def test_purchase_page_shows_the_lot_bin_not_keep(setup, staff):
    from apps.inventory.models import Location, LotLocation

    amazon_de, _nl, bol = setup
    lot = Lot.objects.get(item__number="10365-1", for_part_out=False)
    LotLocation.objects.create(lot=lot, location=Location.objects.create(code="A12"))
    page = staff.get(reverse("inventory:purchase", args=[bol.pk]))
    assert b'placeholder="A12"' in page.content and b'placeholder="keep"' not in page.content


def test_part_out_lines_hide_cost_columns_and_tell_the_stock(setup, staff):
    batch = StockBatch.objects.get(purchase_line__purchase=setup[0])
    staff.post(reverse("inventory:part_out"), {f"b{batch.pk}": "1", "default_condition": "N", "figs": "whole"})
    po = Purchase.objects.filter(part_out_sources__isnull=False).distinct().get()
    page = staff.get(reverse("inventory:purchase", args=[po.pk]))
    assert b">Paid per piece <span" not in page.content and b">Cost per piece <span" not in page.content
    assert b"Not in stock yet: these pieces start a new lot" in page.content
    normal = staff.get(reverse("inventory:purchase", args=[setup[2].pk]))
    assert b">Paid per piece <span" in normal.content and b"In stock: 4 pieces in lot" in normal.content


def test_parts_take_the_condition_of_their_set(setup, staff):
    amazon_de = setup[0]
    batch = StockBatch.objects.get(purchase_line__purchase=amazon_de)  # new sets
    used = draft_purchase_from_bsx([BsxRow(item_type="S", number="10365-1", name="Café", color_id=0, color_name="",
                                           quantity=1, price=Decimal("250"), cost=Decimal("150"), condition="U",
                                           completeness="C", location="", comments="")], supplier_name="Vinted")
    line = used.lines.get()
    staff.post(reverse("inventory:part_out"), {f"b{batch.pk}": "1", f"l{line.pk}": "1", "figs": "whole"})
    po = Purchase.objects.filter(part_out_sources__isnull=False).distinct().get()
    bricks = {l.condition: l.quantity for l in po.lines.filter(item__number="3001")}
    assert bricks == {"N": 10, "U": 10}


def test_part_out_defaults_come_from_settings(setup, staff):
    from apps.inventory.models import InventorySettings

    staff.post(reverse("sales:settings"), {"action": "inventory", "part_out_price_source": "sold_qty",
                                           "part_out_price_fallback": "stock_avg", "part_out_decimals": "3",
                                           "safety_pct": "0", "safety_min_qty": "50", "archive_after_months": "0",
                                           "price_floor": "0"})
    inv = InventorySettings.current()
    assert (inv.part_out_price_source, inv.part_out_price_fallback, inv.part_out_decimals) == ("sold_qty", "stock_avg", 3)
    assert inv.part_out_stockroom is False  # unticked
    page = staff.get(reverse("inventory:part_out"))
    assert b'<option value="sold_qty" selected>' in page.content and b'<option value="3" selected>' in page.content


def test_part_out_a_minifig_line_in_place(setup, staff):
    part_out.store(CatalogItem.objects.get(number="sw0001a"), FIG_SUBSETS)
    fig = CatalogItem.objects.get(number="sw0001a")
    po = draft_purchase_from_bsx([
        BsxRow(item_type="M", number="sw0001a", name="Luke", color_id=0, color_name="", quantity=3,
               price=None, cost=Decimal("4.50"), condition="U", completeness="", location="", comments=""),
        BsxRow(item_type="P", number="973", name="Torso", color_id=11, color_name="Black", quantity=2,
               price=None, cost=Decimal("1.00"), condition="U", completeness="", location="", comments="")],
        supplier_name="Brickfan")
    line = po.lines.get(item=fig)
    page = staff.post(reverse("inventory:purchase", args=[po.pk]), {"action": f"split:{line.pk}"})
    assert page.status_code == 302
    assert not po.lines.filter(item=fig).exists()
    torso = po.lines.get(item__number="973")
    assert torso.quantity == 5  # 2 already there + 3 from the minifigs
    assert torso.price_paid == Decimal("3.1000")  # (2 x 1.00 + 3 x 4.50) / 5: what was paid stays


def test_part_out_all_minifigs_of_a_receipt(setup, staff):
    part_out.store(CatalogItem.objects.get(number="sw0001a"), FIG_SUBSETS)
    po = draft_purchase_from_bsx([BsxRow(item_type="M", number="sw0001a", name="Luke", color_id=0, color_name="",
                                         quantity=2, price=None, cost=None, condition="N", completeness="",
                                         location="", comments="")], supplier_name="Brickfan")
    page = staff.get(reverse("inventory:purchase", args=[po.pk]))
    assert b"Part out 1 minifig" in page.content
    staff.post(reverse("inventory:purchase", args=[po.pk]), {"action": "splitfigs:1"})
    assert [(l.item.number, l.quantity, l.condition) for l in po.lines.all()] == [("973", 2, "N")]


def test_split_a_line_in_two(setup, staff):
    bol = setup[2]
    line = bol.lines.get()
    staff.post(reverse("inventory:purchase", args=[bol.pk]), {"action": f"splitqty:{line.pk}:1"})
    assert sorted(l.quantity for l in bol.lines.all()) == [1, 2]
    new = bol.lines.exclude(pk=line.pk).get()
    assert new.price_paid == line.price_paid and new.receipt_no == line.receipt_no and new.location_code == ""
    staff.post(reverse("inventory:purchase", args=[bol.pk]), {"action": f"splitqty:{new.pk}:1"})  # can't take all
    assert bol.lines.count() == 2


def test_prices_are_fetched_in_the_background(setup):
    from apps.inventory.models import InventorySettings, PricingFormula

    PricingFormula.objects.filter(pk=PricingFormula.current().pk).update(market="eu")
    po = draft_purchase_from_bsx([BsxRow(item_type="P", number="3001", name="Brick", color_id=11, color_name="Black",
                                         quantity=10, price=None, cost=None, condition="U", completeness="",
                                         location="", comments="")], supplier_name="Part-out")
    bl = FakeBL({"eu": {"unit_quantity": 30, "total_quantity": 90, "qty_avg_price": "0.12", "avg_price": "0.12"}})
    assert part_out.auto_fetch(adapter=bl) == []  # not a part-out: no price source
    po.price_source = "smart"
    po.save()
    InventorySettings.objects.update_or_create(pk=InventorySettings.current().pk, defaults={"part_out_auto_prices": False})
    assert part_out.auto_fetch(adapter=bl) == [] and not bl.calls
    InventorySettings.objects.filter(pk=InventorySettings.current().pk).update(part_out_auto_prices=True)
    assert part_out.auto_fetch(adapter=bl) == [f"#{po.number}: 1 priced, 0 without a price"]
    assert po.lines.get().sell_price is not None


def test_progress_is_reported_while_parting_out(setup, staff):
    batch = StockBatch.objects.get(purchase_line__purchase=setup[0])
    staff.post(reverse("inventory:part_out"), {f"b{batch.pk}": "1", "figs": "whole", "progress_key": "abcdef123456"})
    page = staff.get(reverse("inventory:progress") + "?key=abcdef123456")
    assert page.json() == {"done": 1, "total": 1, "text": "Inventories from BrickLink"}
    assert staff.get(reverse("inventory:progress") + "?key=nope").json()["total"] == 0


def test_parting_out_a_line_fetches_prices_right_away(setup, staff, monkeypatch):
    part_out.store(CatalogItem.objects.get(number="sw0001a"), FIG_SUBSETS)
    po = draft_purchase_from_bsx([BsxRow(item_type="M", number="sw0001a", name="Luke", color_id=0, color_name="",
                                         quantity=2, price=None, cost=None, condition="U", completeness="",
                                         location="", comments="")], supplier_name="Brickfan")
    seen = {}

    def fake_fetch(purchase, *, calls=100, adapter=None, stats=None, progress=None):
        seen["calls"], seen["progress"] = calls, progress
        return 1, 0
    monkeypatch.setattr(part_out, "fetch_prices", fake_fetch)
    page = staff.post(reverse("inventory:purchase", args=[po.pk]),
                      {"action": f"split:{po.lines.get().pk}", "progress_key": "abcdef123456"}, follow=True)
    assert seen["calls"] == 200 and seen["progress"].key == "abcdef123456"
    assert "1 new part priced from BrickLink" in " ".join(str(m) for m in page.context["messages"])


def test_four_ways_to_part_out(setup):
    bigger = CatalogItem.objects.create(item_type="S", number="9999-1", name="Box with a set inside")
    part_out.store(bigger, [
        {"match_no": 0, "entries": [{"item": {"no": "10365-1", "type": "SET", "name": "Café"}, "color_id": 0,
                                     "quantity": 1, "extra_quantity": 0, "is_alternate": False, "is_counterpart": False}]},
        {"match_no": 0, "entries": [{"item": {"no": "sw0001a", "type": "MINIFIG", "name": "Luke"}, "color_id": 0,
                                     "quantity": 1, "extra_quantity": 0, "is_alternate": False, "is_counterpart": False}]}])
    part_out.store(CatalogItem.objects.get(number="sw0001a"), FIG_SUBSETS)

    def numbers(mode):
        return {i.number for (i, _c) in part_out.parts({bigger: 1}, figs=mode)}
    assert numbers("whole") == {"10365-1", "sw0001a"}
    assert {"3001", "sw0001a"} <= numbers("sets") and "10365-1" not in numbers("sets")  # sub-set apart, fig whole
    assert numbers("figs") == {"10365-1", "973"}  # fig apart, sub-set whole
    assert "sw0001a" not in numbers("all") and "10365-1" not in numbers("all") and "973" in numbers("all")


def test_moving_there_and_back_keeps_batches_costs_and_sold_right(setup, staff):
    from apps.purchasing import costs, landed

    sale = Lot.objects.get(item__number="10365-1", for_part_out=False)
    batches_before = StockBatch.objects.count()
    value = lambda: sum(b.quantity_remaining * b.unit_cost for b in StockBatch.objects.all())  # noqa: E731
    value_before = value()
    staff.post(reverse("inventory:lot", args=[sale.pk]), {"action": "aside", "quantity": "3", "tab": "stock"})
    aside = Lot.objects.get(item__number="10365-1", for_part_out=True)
    assert value() == value_before  # same pieces, same cost: the stock value doesn't move
    staff.post(reverse("inventory:lot", args=[aside.pk]), {"action": "back", "quantity": "3", "tab": "stock"})
    assert value() == value_before
    # back in their own batches: nothing left over in extra batches, the purchase batches are whole again
    assert StockBatch.objects.filter(quantity_remaining__gt=0).count() == batches_before
    de = StockBatch.objects.get(purchase_line__purchase=setup[0])
    assert (de.quantity_received, de.quantity_remaining, costs.moved_out(de)) == (2, 2, 0)

    # put aside again, then correct the purchase cost: the moved sets follow, and nothing counts as sold
    staff.post(reverse("inventory:lot", args=[sale.pk]), {"action": "aside", "quantity": "1", "tab": "stock"})
    costs.correct_batch_cost(de, Decimal("170"), reason="Invoice credit")
    assert aside.batches.get(quantity_remaining=1).unit_cost == Decimal("170")
    line = de.purchase_line
    line.price_paid = Decimal("150")
    line.save()
    plan = landed.compute(setup[0])
    assert all(c["sold"] == 0 for c in plan.changes())


def test_background_price_progress_is_shown_and_polled(setup, staff):
    from apps.inventory.models import InventorySettings

    inv = InventorySettings.current()
    inv.part_out_auto_prices = True
    inv.save()
    po = draft_purchase_from_bsx([BsxRow(item_type="P", number=n, name="", color_id=11, color_name="Black",
                                         quantity=3, price=None, cost=None, condition="U", completeness="",
                                         location="", comments="") for n in ("3001", "3002")], supplier_name="Part-out")
    po.price_source = "smart"
    po.save()
    first = po.lines.order_by("id").first()
    first.sell_price = Decimal("0.12")
    first.save()
    url = reverse("inventory:purchase", args=[po.pk])
    html = staff.get(url).content.decode()
    assert 'id="pprog"' in html and "1 / 2</b> new lots have a price" in html
    answer = staff.get(reverse("inventory:purchase_prices", args=[po.pk])).json()
    assert answer == {"priced": 1, "total": 2, "prices": {str(first.pk): "0.12"}}
