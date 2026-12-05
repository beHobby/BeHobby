from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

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


def test_type_tabs_count_lots_with_the_other_filters(staff, stock):
    resp = staff.get(reverse("inventory:list"), {"type": "P", "condition": "U"})
    assert [(v, n, on) for v, _, n, on, _ in resp.context["tabs"]] == [("", 2, False), ("S", 1, False), ("P", 1, True)]
    assert [lot.pk for lot in resp.context["rows"]] == [stock["part"].pk]
    assert resp.context["base_query"] == "condition=U&"  # the tabs keep the filters but not the type
    page = resp.content.decode()
    # clicking Sets adds it to Parts (several types at once); clicking Parts again takes it off
    assert 'href="?condition=U&amp;type=S&amp;type=P&amp;"' in page and 'href="?condition=U&amp;"' in page
    assert ("Used", "type=P&") in resp.context["chips"]  # the chip takes the condition off, keeps the type


def test_several_item_types_together(staff, stock):
    both = staff.get(reverse("inventory:list"), {"type": ["S", "P"]}).context
    assert {lot.pk for lot in both["rows"]} == {stock["set"].pk, stock["part"].pk}
    assert both["f"].type == "SP"
    assert {lot.pk for lot in staff.get(reverse("inventory:list"), {"type": "PS"}).context["rows"]} == {
        stock["set"].pk, stock["part"].pk}
    assert staff.get(reverse("inventory:list"), {"type": "G"}).context["rows"] == []


def test_sold_out_filter(staff, stock):
    stock["part"].batches.update(quantity_remaining=0)
    assert [lot.pk for lot in staff.get(reverse("inventory:list")).context["rows"]] == [stock["set"].pk]
    assert [lot.pk for lot in staff.get(reverse("inventory:list"), {"stock": "out"}).context["rows"]] == [stock["part"].pk]


def test_lot_page_edits_price_locations_and_quantity(staff, stock):
    lot = stock["set"]
    url = reverse("inventory:lot", args=[lot.pk])
    page = staff.get(url)
    assert page.status_code == 200 and page.context["avg_cost"] == Decimal("940") / 3
    staff.post(url, {"action": "save", "price": "479,99", "comments": "Box dented", "is_listed": "1", "bulk": "1",
                     "min_price": "450", "sale_percent": "5", "completeness": "S", "ean": "5702016914177"})
    lot.refresh_from_db()
    assert (lot.price, lot.comments, lot.is_listed) == (Decimal("479.99"), "Box dented", True)
    assert (lot.min_price, lot.sale_percent, lot.completeness, lot.item.ean) == (
        Decimal("450"), Decimal("5"), "S", "5702016914177")
    assert LotPriceHistory.objects.get(lot=lot).old_price == Decimal("499.99")
    staff.post(url, {"action": "move", "new_location": "S1", "mode": "replace"})
    staff.post(url, {"action": "move", "new_location": "S2", "mode": "add"})
    assert list(LotLocation.objects.filter(lot=lot).order_by("-is_primary").values_list("location__code", flat=True)) == ["S1", "S2"]
    staff.post(url, {"action": "move", "new_location": "S2", "mode": "replace"})
    assert list(LotLocation.objects.filter(lot=lot).values_list("location__code", "is_primary")) == [("S2", True)]
    assert StockMovement.objects.filter(lot=lot, kind="move").count() == 3
    staff.post(url, {"action": "save", "price": "479.99", "bulk": "1", "sale_percent": "0"})
    assert not Lot.objects.get(pk=lot.pk).is_listed  # unticked = stockroom
    first = lot.batches.order_by("received_at").first()
    staff.post(url, {"action": "batches", f"b{first.pk}": "0", "reason": "Damaged"})
    assert lot.quantity == 2
    m = StockMovement.objects.get(lot=lot, kind="correction")
    assert (m.quantity, m.reason, m.unit_cost) == (-1, "Damaged", Decimal("300"))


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


def test_batch_quantities(staff, stock):
    lot = stock["set"]
    old, new = lot.batches.order_by("received_at")
    staff.post(reverse("inventory:lot", args=[lot.pk]), {"action": "batches", f"b{old.pk}": "0", f"b{new.pk}": "2",
                                                         "reason": "Sold at fair"})
    old.refresh_from_db()
    assert (old.quantity_remaining, lot.quantity) == (0, 2)
    assert StockMovement.objects.get(lot=lot, kind="correction").reason == "Sold at fair"


class FakeBrickLink:
    def __init__(self):
        self.calls = []

    def _call(self, method, path, params=None, label=None):
        self.calls.append(path)
        if path.endswith("/price") and params["guide_type"] == "sold":
            return {"unit_quantity": 3, "total_quantity": 5, "min_price": "0.04", "max_price": "0.10",
                    "avg_price": "0.07", "qty_avg_price": "0.06",
                    "price_detail": [{"quantity": 2, "unit_price": "0.05", "date_ordered": "2026-10-03T10:00:00.000Z"},
                                     {"quantity": 3, "unit_price": "0.07", "date_ordered": "2026-11-12T10:00:00.000Z"}]}
        if path.endswith("/price"):
            return {"unit_quantity": 40, "total_quantity": 495, "min_price": "0.03", "avg_price": "0.08"}
        if path.endswith("/supersets"):
            return [{"color_id": 11, "entries": [{"item": {"type": "SET", "no": "75367-1", "name": "Venator &#40;UCS&#41;"}, "quantity": 4},
                                                 {"item": {"type": "SET", "no": "10300-1"}},
                                                 {"item": {"type": "MINIFIG", "no": "sw0001a"}}]}]
        return []


def test_market_panel_from_cache(staff, stock, monkeypatch):
    from apps.channels import market

    from apps.inventory.models import PricingFormula

    PricingFormula.objects.filter(pk=PricingFormula.current().pk).update(market="")  # the shop's market: worldwide
    fake = FakeBrickLink()
    lot = stock["part"]
    market.refresh(lot.item, lot.color_id, lot.condition, adapter=fake)
    assert len(fake.calls) == 3  # a part has no subsets call
    page = staff.get(reverse("inventory:lot", args=[lot.pk]))
    m = page.context["market"]
    assert (m["sold"]["qty"], m["stock"]["qty"], m["sell_through"]) == (5, 495, 1)
    assert m["appears"] == {"sets": 2, "minifigs": 1, "other": 0}
    assert [(x["month"], x["qty"], x["avg"]) for x in m["months"]] == [
        ("2026-10", 2, Decimal("0.05")), ("2026-11", 3, Decimal("0.07"))]
    assert "Sell-through 1%" in page.content.decode()
    # Sets tab: the sets it is in, sorted, with a link to our own lot when we have that set in stock
    assert [(r["no"], r["quantity"], r["lot"]) for r in page.context["in_sets"]] == [
        ("10300-1", 0, None), ("75367-1", 4, stock["set"].pk)]
    venator = page.context["in_sets"][1]
    assert (venator["name"], venator["in_stock"]) == ("Venator (UCS)", 3)  # BrickLink's &#40; unescaped; 3 units over 2 batches
    assert "<b>3</b> in stock" in page.content.decode()
    assert venator["color"] is None  # sets have no colour; parts show theirs
    assert [r["no"] for r in page.context["in_minifigs"]] == ["sw0001a"]


def test_lot_forms_come_back_to_their_tab(staff, stock):
    resp = staff.post(reverse("inventory:lot", args=[stock["part"].pk]), {"action": "market", "tab": "price-guide"})
    assert resp.url.endswith("#price-guide")
    resp = staff.post(reverse("inventory:lot", args=[stock["part"].pk]), {"action": "market", "tab": "x\"><"})
    assert "#" not in resp.url


def test_market_refresh_without_channel_says_so(staff, stock):
    resp = staff.post(reverse("inventory:lot", args=[stock["part"].pk]), {"action": "market"}, follow=True)
    assert "Couldn" in resp.content.decode()


def test_correct_batch_cost_from_lot_page_fixes_sold_units_too(staff, stock):
    from apps.inventory.models import CostAdjustment
    from apps.sales.models import OrderLineCost

    lot = stock["set"]
    old, new = lot.batches.order_by("received_at")
    sold = OrderLineCost.objects.create(order_line=_sold_line(lot), batch=old, quantity=1, unit_cost=old.unit_cost)
    url = reverse("inventory:lot", args=[lot.pk])
    staff.post(url, {"action": "batches", f"c{old.pk}": "250", f"b{old.pk}": "1", f"b{new.pk}": "2", "reason": ""})
    assert lot.batches.get(pk=old.pk).unit_cost == Decimal("300")  # no reason, nothing changed
    staff.post(url, {"action": "batches", f"c{old.pk}": "250", f"c{new.pk}": "320", f"b{old.pk}": "1",
                     f"b{new.pk}": "2", "reason": "Invoice had shipping included"})
    old.refresh_from_db()
    sold.refresh_from_db()
    assert (old.unit_cost, old.purchase_line.unit_cost, sold.unit_cost) == (Decimal("250"), Decimal("250"), Decimal("250"))
    adj = CostAdjustment.objects.get()
    assert (adj.old_unit_cost, adj.reason) == (Decimal("300"), "Invoice had shipping included")
    assert lot.quantity == 3


def _sold_line(lot):
    from apps.channels.models import Channel
    from apps.sales.models import OrderLine, SalesOrder

    ch = Channel.objects.create(name="Shop", kind=Channel.Kind.WOOCOMMERCE)
    from django.utils import timezone
    order = SalesOrder.objects.create(channel=ch, number=1, channel_order_ref="1", status=SalesOrder.Status.SHIPPED,
                                      ordered_at=timezone.now())
    return OrderLine.objects.create(order=order, lot=lot, quantity=1, unit_price=Decimal("499.99"))


def test_respread_posted_purchase_by_price(staff, stock):
    purchase = Purchase.objects.get(number=1)  # set 300 + 2 x 320, part 100 x 0.02 -> total 942
    url = reverse("inventory:purchase", args=[purchase.pk])
    assert staff.get(url).context["batch_total"] == Decimal("942")
    staff.post(url, {"action": "respread", "total": "942", "reason": "Spread by price"})
    batches = {b.lot_id: b for b in stock["part"].batches.all()}
    part = batches[stock["part"].pk]
    # 100 parts at 0.05 = 5 against 3 sets at 499.99: the parts get 942 * 5 / 1504.97
    assert part.unit_cost == Decimal("0.0313")
    purchase.refresh_from_db()
    assert purchase.invoice_total == Decimal("942")
    from apps.inventory.models import StockBatch
    assert abs(sum(b.unit_cost * b.quantity_received for b in StockBatch.objects.filter(purchase_line__purchase=purchase))
               - Decimal("942")) < Decimal("0.01")


def test_contains_counts_lots_and_pieces():
    from apps.channels.market import contains

    data = [{"match_no": 0, "entries": [{"quantity": 4}, {"quantity": 1, "is_counterpart": True}]},
            {"match_no": 1, "entries": [{"quantity": 2}, {"quantity": 3, "is_alternate": True}]}]
    assert contains(data) == {"lots": 2, "pieces": 6}


def test_one_market_setting_and_the_lot_page_can_look_at_another(staff, stock, monkeypatch):
    from apps.channels import market
    from apps.inventory.models import PricingFormula

    calls = []
    real = market.refresh
    monkeypatch.setattr(market, "refresh", lambda *a, **kw: calls.append(kw.get("market")) or real(*a, adapter=FakeBrickLink(), **kw))
    lot = stock["part"]
    url = reverse("inventory:lot", args=[lot.pk])
    assert staff.get(url).context["market"]["market"] == PricingFormula.current().market == "eu"  # Settings › Price formula
    resp = staff.post(url, {"action": "set_market", "market": "BE"})
    assert resp.url == url + "?market=BE#price-guide" and calls == ["BE"]
    page = staff.get(url + "?market=BE")
    assert page.context["market"]["market_label"] == "Belgium" and page.context["market"]["sold"]["qty"] == 5
    assert PricingFormula.current().market == "eu"  # only a look: the setting stays
    staff.post(url, {"action": "market", "market": "BE"})  # Refresh refreshes the market shown
    assert calls == ["BE", "BE"]
    fake = FakeBrickLink()
    real(lot.item, lot.color_id, lot.condition, adapter=fake, market="eu")
    assert fake.calls  # region goes as region=eu, a country as country_code


def test_old_sales_are_left_out_of_the_chart():
    from apps.channels.market import monthly_sales

    data = {"price_detail": [{"quantity": 1, "unit_price": "30", "date_ordered": "2023-08-01T00:00:00Z"},
                             {"quantity": 2, "unit_price": "40", "date_ordered": "2026-07-01T00:00:00Z"}]}
    assert [m["month"] for m in monthly_sales(data, "2026-06")] == ["2026-07"]


def test_markup_is_on_cost_excl_vat():
    from apps.inventory.views import markup_on_cost

    assert round(markup_on_cost(Decimal("114.54"), Decimal("81.66")), 1) == Decimal("15.9")
    assert markup_on_cost(Decimal("1"), None) is None and markup_on_cost(Decimal("1"), Decimal(0)) is None


def test_lot_page_shows_profit_per_unit(staff, stock):
    page = staff.get(reverse("inventory:lot", args=[stock["set"].pk]))
    # 499.99 incl. VAT = 413.21 excl.; FIFO avg cost of the 3 units (300 + 2 x 320) / 3 = 313.33
    assert round(page.context["profit"], 2) == Decimal("99.88")
    assert round(page.context["markup"]) == 32
    assert "% on cost" in page.content.decode()


def test_prices_say_incl_vat_and_costs_excl_vat(staff, stock, settings):
    from apps.core.vat import excl_vat

    page = staff.get(reverse("inventory:lot", args=[stock["set"].pk])).content.decode()
    assert "€413.21 excl. VAT" in page  # 499.99 incl. 21%
    assert "Price <span class=\"vat\">incl. VAT</span>" in page and "Unit cost <span class=\"vat\">excl. VAT</span>" in page
    settings.SHOP_VAT_RATE = "6"
    assert round(excl_vat(Decimal("10.60")), 2) == Decimal("10.00")


def test_contains_tab_shows_colour_and_pieces_in_stock(staff, stock):
    from django.utils import timezone

    from apps.channels.models import MarketInfo

    s = stock["set"]
    for kind, data in (("supersets", []), ("subsets", [{"match_no": 0, "entries": [
            {"item": {"type": "PART", "no": "3001", "name": "Brick 2 x 4"}, "color_id": 11, "quantity": 7}]}])):
        MarketInfo.objects.create(item=s.item, color_id=0, condition="", kind=kind, market="",
                                  data=data, fetched_at=timezone.now())
    page = staff.get(reverse("inventory:lot", args=[s.pk]))
    part = page.context["contains_list"][0]
    assert (part["color"].name, part["in_stock"], part["lot"]) == ("Black", 100, stock["part"].pk)
    html = page.content.decode()
    assert "<b>100</b> in stock" in html and '<span class="rcol">' in html


def test_bricqer_style_filters(staff, stock):
    from apps.catalog.models import Category

    bricks = Category.objects.create(id=5, name="Brick")
    stock["part"].item.category = Category.objects.create(id=6, name="Brick, Plain", parent=bricks)
    stock["part"].item.save()
    Lot.objects.filter(pk=stock["part"].pk).update(bulk=10, remarks="Check scratches", sale_percent=5)
    Lot.objects.filter(pk=stock["set"].pk).update(price_locked=True)
    url = reverse("inventory:list")

    def pks(**params):
        return {lot.pk for lot in staff.get(url, params).context["rows"]}

    part, set_ = stock["part"].pk, stock["set"].pk
    assert pks(color=11) == {part} and pks(color=0) == {set_}
    assert pks(category=5) == {part} and pks(category=6) == {part}  # a parent category includes its children
    assert pks(qmin=50) == {part} and pks(qmax=3) == {set_} and pks(qmin=4, qmax=99) == set()
    assert pks(bulk="yes") == {part} and pks(bulk="no") == {set_}
    assert pks(pmin="1") == {set_} and pks(pmax="0,10") == {part}
    assert pks(sale="yes") == {part} and pks(locked="yes") == {set_} and pks(locked="no") == {part}
    assert pks(purchase=1) == {part, set_} and pks(purchase=2) == set()
    assert pks(note="scratch") == {part} and pks(has_note="no") == {set_}
    assert pks(pmin="abc", qmin="-1") == {part, set_}  # nonsense is ignored
    resp = staff.get(url, {"type": "P"})
    assert [(c["color__name"], c["n"]) for c in resp.context["colors"]] == [("Black", 1)]
    assert [c["item__category__name"] for c in resp.context["categories"]] == ["Brick, Plain"]
    assert [p["purchase_line__purchase__number"] for p in resp.context["purchases"]] == [1]
    page = staff.get(url, {"color": 11}).content.decode()
    assert "Colour: Black" in page and "Photo search" in page and "Clear all" in page
    assert 'class="achip" href="?"' in page  # the Black chip takes the colour off


class FakeResponse:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


def test_photo_search_shows_what_we_have(staff, stock, monkeypatch):
    from apps.inventory import brickognize

    sent = {}

    def post(url, **kw):
        sent.update(url=url, **kw)
        return FakeResponse(200, {"listing_id": "qry-1", "bounding_box": {}, "colors": [{"id": "11", "name": "Black", "score": .9}], "items": [
            {"id": "3001", "name": "Brick 2 x 4", "img_url": "https://img/3001.png", "category": "Brick", "type": "part", "score": .93,
             "external_sites": [{"name": "bricklink", "url": "https://www.bricklink.com/v2/catalog/catalogitem.page?P=3001"}]},
            {"id": "75367", "name": "Venator", "img_url": "", "category": None, "type": "set", "score": .6, "external_sites": []},
            {"id": "sw0001", "name": "Luke", "img_url": "", "category": None, "type": "fig", "score": .55, "external_sites": []},
        ]})

    monkeypatch.setattr(brickognize.requests, "post", post)
    photo = SimpleUploadedFile("p.jpg", b"\xff\xd8jpeg", content_type="image/jpeg")
    j = staff.post(reverse("inventory:scan"), {"photo": photo, "kind": "P"}).json()
    assert sent["url"].endswith("/predict/parts/") and sent["params"]["predict_color"] == "true"
    assert [(i["sku"], i["lots"], i["units"]) for i in j["items"]] == [("P3001", 1, 100), ("S75367-1", 1, 3), ("Msw0001", 0, 0)]
    assert j["colors"][0] == {"name": "Black", "id": 11, "rgb": "", "score": 90}


def test_photo_search_errors(staff, db, monkeypatch):
    from apps.inventory import brickognize

    url = reverse("inventory:scan")
    assert staff.post(url, {}).status_code == 400
    text = SimpleUploadedFile("a.txt", b"hi", content_type="text/plain")
    assert "isn't a photo" in staff.post(url, {"photo": text}).json()["error"]

    def down(url, **kw):
        raise brickognize.requests.ConnectionError("x")

    monkeypatch.setattr(brickognize.requests, "post", down)
    photo = SimpleUploadedFile("p.jpg", b"\xff\xd8", content_type="image/jpeg")
    assert "can't be reached" in staff.post(url, {"photo": photo}).json()["error"]
    assert staff.get(url).status_code == 405


def test_every_column_sorts_both_ways(staff, stock):
    from apps.inventory.models import Location

    LotLocation.objects.create(lot=stock["set"], location=Location.objects.create(code="Z9"))
    LotLocation.objects.create(lot=stock["part"], location=Location.objects.create(code="A1"))
    url = reverse("inventory:list")
    part, set_ = stock["part"].pk, stock["set"].pk

    def order(**params):
        return [lot.pk for lot in staff.get(url, params).context["rows"]]

    # set: 3 pcs, €499.99, avg cost 313.33 (on cost +29%); part: 100 pcs, €0.05, cost 0.02 (on cost +107%)
    for key, first in [("item", part), ("name", part), ("location", part), ("qty", part),
                       ("price", set_), ("cost", set_), ("markup", part), ("value", set_)]:
        assert order(sort=key)[0] == first, key
        flipped = "asc" if key in ("qty", "price", "cost", "markup", "value") else "desc"
        assert order(sort=key, dir=flipped)[0] != first, key
    assert order(sort="color") == order(sort="color", dir="desc")[::-1]
    heads = {c.key: h for c, h in staff.get(url, {"sort": "price", "type": "P"}).context["head_cells"]}
    assert heads["price"] == {"href": "?type=P&sort=price&dir=asc", "on": True, "arrow": "↓"}
    assert heads["color"]["href"] == "?type=P&sort=color" and heads["qty"]["href"] == "?type=P&sort=qty"


def test_columns_can_be_chosen_and_ordered(staff, stock):
    from apps.inventory import columns
    from apps.sales.models import OrderLine, SalesOrder
    from apps.channels.models import Channel
    from django.utils import timezone

    url = reverse("inventory:list")
    assert [c.key for c in staff.get(url).context["columns"]] == columns.DEFAULT
    resp = staff.post(reverse("inventory:columns"), {"col": ["qty", "item", "last_sold", "sold_days", "sold_qty",
                                                             "price_updated", "bogus", "qty", "profit", "value"],
                                                     "next": "/inventory/?type=P", "action": "save"})
    assert resp["Location"] == "/inventory/?type=P"
    resp = staff.get(url)
    assert [c.key for c in resp.context["columns"]] == ["qty", "item", "last_sold", "sold_days", "sold_qty",
                                                        "price_updated", "profit", "value"]
    chooser = resp.context["chooser"]
    assert [c.key for c, on in chooser if on][:2] == ["qty", "item"] and len(chooser) == len(columns.COLUMNS)
    part = {lot.pk: lot for lot in resp.context["rows"]}[stock["part"].pk]
    assert (part.last_sold, part.sold_days, part.sold_qty, part.stock_value) == (None, None, 0, Decimal("5.0000"))
    # an order 3 days ago
    order = SalesOrder.objects.create(number=1, channel=Channel.objects.create(name="BrickLink", kind="bricklink"),
                                      channel_order_ref="1", ordered_at=timezone.now() - timezone.timedelta(days=3))
    OrderLine.objects.create(order=order, lot=stock["part"], quantity=7, unit_price=Decimal("0.05"))
    part = {lot.pk: lot for lot in staff.get(url).context["rows"]}[stock["part"].pk]
    assert (part.sold_days, part.sold_qty) == (3, 7)
    for key in ("last_sold", "sold_days", "sold_qty", "price_updated", "bulk", "sale"):
        assert staff.get(url, {"sort": key}).status_code == 200, key
    assert [lot.pk for lot in staff.get(url, {"sort": "sold_qty"}).context["rows"]][0] == stock["part"].pk
    assert [lot.pk for lot in staff.get(url, {"sort": "sold_days"}).context["rows"]][0] == stock["part"].pk
    # every column renders
    staff.post(reverse("inventory:columns"), {"col": [c.key for c in columns.COLUMNS]})
    page = staff.get(url).content.decode()
    assert "Smart price" in page and "Last sold (days)" in page and "no price guide yet" in page
    staff.post(reverse("inventory:columns"), {"action": "reset", "next": "https://evil.example/"})
    assert [c.key for c in staff.get(url).context["columns"]] == columns.DEFAULT


def test_phone_camera_pairs_and_sends_matches_to_the_computer(staff, stock, client, monkeypatch):
    from django.test import Client

    from apps.inventory import brickognize
    from apps.inventory.models import PhoneLink

    j = staff.post(reverse("inventory:phone_link")).json()
    assert len(j["code"]) == 6 and j["url"].endswith(f"/inventory/phone/{j['token']}/")
    assert staff.post(reverse("inventory:phone_link")).json()["token"] == j["token"]  # the same link while valid
    polled = staff.get(j["poll"]).json()
    assert polled == {"phone_seen": None, "last": 0, "results": []}

    phone = Client(enforce_csrf_checks=False)  # the phone is not logged in
    assert phone.post(reverse("inventory:phone_code"), {"code": j["code"].lower()})["Location"].endswith(j["token"] + "/")
    assert "unknown or has expired" in phone.post(reverse("inventory:phone_code"), {"code": "ZZZZZZ"}).content.decode()
    page = phone.get(reverse("inventory:phone", args=[j["token"]]))
    assert page.status_code == 200 and "Take a photo" in page.content.decode()

    monkeypatch.setattr(brickognize.requests, "post", lambda url, **kw: FakeResponse(200, {"items": [
        {"id": "3001", "name": "Brick 2 x 4", "img_url": "", "category": "Brick", "type": "part", "score": .9,
         "external_sites": []}]}))
    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(buf, "JPEG")
    photo = SimpleUploadedFile("p.jpg", buf.getvalue(), content_type="image/jpeg")
    r = phone.post(reverse("inventory:phone", args=[j["token"]]), {"photo": photo, "kind": "P"}).json()
    assert r["items"][0]["lots"] == 1
    polled = staff.get(j["poll"] + "?after=0").json()
    assert polled["last"] == 1 and polled["phone_seen"]
    assert polled["results"][0]["photo"].startswith("data:image/jpeg;base64,")
    assert polled["results"][0]["items"][0]["sku"] == "P3001"
    assert staff.get(j["poll"] + "?after=1").json()["results"] == []

    # someone else's link or an expired one
    other = Client()
    from django.contrib.auth.models import User
    other.force_login(User.objects.create_user("ann", password="x", is_staff=True))
    assert other.get(j["poll"]).status_code == 404
    PhoneLink.objects.update(created_at=PhoneLink.objects.get().created_at - timezone.timedelta(hours=9))
    assert phone.get(reverse("inventory:phone", args=[j["token"]])).status_code == 404
    assert staff.post(reverse("inventory:phone_link")).json()["token"] != j["token"]
    assert PhoneLink.objects.count() == 1  # the expired link is cleaned up
    assert Client().post(reverse("inventory:phone_link")).status_code == 302  # computers must be logged in


def test_qr_code_scales_without_cropping(monkeypatch):
    """A fixed-size SVG gets cut off when the page sizes it; the QR must carry a viewBox (segno omitsize)."""
    import sys
    import types

    from apps.inventory import phone

    seen = {}

    class Code:
        def svg_inline(self, **kw):
            seen.update(kw)
            return "<svg viewBox='0 0 45 45'></svg>"

    monkeypatch.setitem(sys.modules, "segno", types.SimpleNamespace(make=lambda url, error: seen.update(url=url) or Code()))
    assert phone.qr_svg("https://app.example/inventory/phone/abc/").startswith("<svg")
    assert seen["omitsize"] is True and seen["border"] >= 4 and "scale" not in seen
