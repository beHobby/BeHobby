from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.channels.models import MarketInfo, SyncOutbox
from apps.inventory import repricing
from apps.inventory.models import Lot, LotPriceHistory, PricingFormula
from apps.inventory.repricing import percent_for


def guide(lot, *, sold_qty, stock_qty, avg, times=50, market="eu", color=None):
    color = lot.color_id if color is None else color
    now = timezone.now()
    MarketInfo.objects.create(item=lot.item, color_id=color, condition=lot.condition, kind="sold", market=market,
                              data={"unit_quantity": times, "total_quantity": sold_qty, "qty_avg_price": avg},
                              fetched_at=now)
    MarketInfo.objects.create(item=lot.item, color_id=color, condition=lot.condition, kind="stock", market=market,
                              data={"unit_quantity": 10, "total_quantity": stock_qty}, fetched_at=now)


def test_percent_follows_the_points_smoothly():
    pts = [(6, 15), (12, 10), (24, 0), (48, -15), (120, -30)]
    assert percent_for(2, pts) == 15 and percent_for(500, pts) == -30
    assert percent_for(24, pts) == 0
    assert percent_for(12 * 2 ** 0.5, pts) == pytest.approx(5)  # halfway on a log scale between 12 and 24
    assert percent_for(23.9, pts) > 0 > percent_for(24.1, pts)  # no jump around a point


def test_part_overstocked_goes_below_market_set_selling_fast_goes_above(db, stock):
    part, set_lot = stock["part"], stock["set"]
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")  # 100 sold/month, 120 months of stock -> -30%
    guide(set_lot, sold_qty=60, stock_qty=30, avg="600", color=0)  # 3 months -> +20%
    run = repricing.run()
    by_lot = {s.lot.pk: s for s in run.suggestions}
    assert by_lot[part.pk].months == 120 and by_lot[part.pk].price == Decimal("0.07")
    assert by_lot[set_lot.pk].price == Decimal("720.00")


def test_floors_and_locked_lots(db, stock):
    part, set_lot = stock["part"], stock["set"]
    guide(part, sold_qty=600, stock_qty=12000, avg="0.02")  # -30% -> 0.014, below cost 0.02 + 21% VAT
    guide(set_lot, sold_qty=60, stock_qty=30, avg="600", color=0)
    set_lot.price_locked = True
    set_lot.save()
    by_lot = {s.lot.pk: s for s in repricing.run().suggestions}
    assert (by_lot[part.pk].price, by_lot[part.pk].floor) == (Decimal("0.03"), "cost")
    assert by_lot[set_lot.pk].price is None and by_lot[set_lot.pk].skipped == "locked"
    part.min_price = Decimal("0.05")
    part.save()
    s = repricing.run().suggestions
    assert {x.lot.pk: x for x in s}[part.pk].floor == "min price"


def test_too_few_sales_falls_back_to_worldwide(db, stock):
    part = stock["part"]
    guide(part, sold_qty=3, stock_qty=100, avg="0.50", times=2)
    s = {x.lot.pk: x for x in repricing.run().suggestions}[part.pk]
    assert s.skipped == "too few sales"
    guide(part, sold_qty=600, stock_qty=2400, avg="0.10", market="")  # 24 months -> market price
    s = {x.lot.pk: x for x in repricing.run().suggestions}[part.pk]
    assert s.guide.market == "" and s.price == Decimal("0.10")


def test_apply_changes_only_lots_besync_manages(db, stock, bl_channel):
    part, set_lot = stock["part"], stock["set"]
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")
    guide(set_lot, sold_qty=60, stock_qty=30, avg="600", color=0)
    set_lot.managed_by = Lot.ManagedBy.BRICQER
    set_lot.save()
    run = repricing.run()
    assert repricing.apply(run.changes) == 1
    part.refresh_from_db()
    set_lot.refresh_from_db()
    assert part.price == Decimal("0.07") and set_lot.price == Decimal("499.99")
    assert LotPriceHistory.objects.get(lot=part).source == "price formula"


class FakeBL:
    def __init__(self):
        self.calls = []

    def _call(self, method, path, params=None, label=None):
        self.calls.append((path, params))
        sold = params["guide_type"] == "sold"
        return {"unit_quantity": 3 if sold else 9, "total_quantity": 30 if sold else 90, "qty_avg_price": "0.08"}


def test_nightly_refresh_fetches_missing_first_within_the_call_limit(db, stock):
    part, set_lot = stock["part"], stock["set"]
    old = timezone.now() - timedelta(days=30)
    guide(set_lot, sold_qty=60, stock_qty=30, avg="600", color=0)
    MarketInfo.objects.filter(item=set_lot.item).update(fetched_at=old)
    formula = PricingFormula.current()
    assert [k[0] for k in repricing.refresh_queue(formula)] == [part.item, set_lot.item]
    bl = FakeBL()
    r = repricing.refresh_guides(formula, max_calls=4, adapter=bl)
    # the part (missing) first: 2 EU calls, then 2 worldwide because it had only 3 sales; the set waits
    assert (r.fetched, r.world, r.calls, r.left, r.stopped) == (1, 1, 4, 1, "call limit")
    assert bl.calls[0][1]["region"] == "eu" and "region" not in bl.calls[2][1]
    assert MarketInfo.objects.filter(item=part.item, market="eu", kind="sold").exists()


def test_pricing_page_saves_the_formula_and_exports_bricqer_prices(client, django_user_model, stock):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    part = stock["part"]
    part.managed_by, part.bricqer_definition_no = Lot.ManagedBy.BRICQER, 1257
    part.save()
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")
    url = reverse("inventory:pricing")
    page = client.get(url)
    assert page.status_code == 200 and page.context["n_changes"] == 1 and page.context["bricqer"] == 1
    csv = client.get(url, {"export": "bricqer"}).content.decode()
    assert "1257,Part,3001,11,U,0.05,0.06" in csv  # 0.07 incl. Bricqer's 10% -> 0.06 in Bricqer
    post = {"action": "formula", "market": "eu", "min_sales": "5", "min_markup_pct": "10", "min_piece_price": "0,02",
            "daily_refresh_calls": "1500", "parts_m0": "6", "parts_p0": "+15", "parts_m1": "24", "parts_p1": "0",
            "parts_m2": "120", "parts_p2": "-20", "figs_m0": "3", "figs_p0": "20", "figs_m1": "120", "figs_p1": "-10"}
    client.post(url, post)
    f = PricingFormula.current()
    assert f.parts_points == [[6, 15], [24, 0], [120, -20]] and f.min_markup_pct == 10
    client.post(url, {**post, "parts_m1": "", "parts_p1": "", "parts_m2": "", "parts_p2": ""})
    assert PricingFormula.current().parts_points == [[6, 15], [24, 0], [120, -20]]  # one point is refused
    assert not SyncOutbox.objects.exists()


def test_lot_page_shows_the_smart_price(client, django_user_model, stock):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    part = stock["part"]
    page = client.get(reverse("inventory:lot", args=[part.pk]))
    assert page.context["smart"].skipped == "no price guide yet" and "No smart price" in page.content.decode()
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")
    html = client.get(reverse("inventory:lot", args=[part.pk])).content.decode()
    assert 'data-smart="0.07"' in html and "Smart price" in html and "120 months of stock" in html


def test_min_price_button_offers_cost_plus_vat(client, django_user_model, stock):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    page = client.get(reverse("inventory:lot", args=[stock["set"].pk]))
    # avg cost (300 + 2 x 320) / 3 = 313.33 excl. VAT -> 379.14 incl. 21% VAT, rounded up to the cent
    assert page.context["cost_floor"] == Decimal("379.14") and 'data-cost="379.14"' in page.content.decode()


def test_locked_lot_still_shows_its_smart_price(client, django_user_model, stock):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True))
    part = stock["part"]
    part.price_locked = True
    part.save()
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")
    html = client.get(reverse("inventory:lot", args=[part.pk])).content.decode()
    assert 'data-smart="0.07"' in html and "This price is locked" in html
    assert {s.lot.pk: s for s in repricing.run().suggestions}[part.pk].skipped == "locked"  # the formula still leaves it


def test_smart_price_box_explains_the_steps_and_the_floor(client, django_user_model, stock):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True))
    part = stock["part"]
    guide(part, sold_qty=600, stock_qty=12000, avg="0.02")  # -30% -> 0.014, below cost 0.02 + VAT
    html = client.get(reverse("inventory:lot", args=[part.pk])).content.decode()
    assert "Overstocked: 120 months of stock for sale, so -30%" in html and "€0.01</b>" in html
    assert "raised to your cost + VAT" in html and "the smart price is 40% lower" in html


def test_smart_price_is_kept_on_the_lot_for_filters_and_sorting(client, django_user_model, stock):
    part, set_lot = stock["part"], stock["set"]
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")  # suggests 0.07 for a 0.05 lot: 40% higher
    guide(set_lot, sold_qty=60, stock_qty=30, avg="300", color=0)  # suggests less than 499.99
    assert repricing.store_all() == 2
    part.refresh_from_db()
    assert (part.smart_price, part.guide_avg, part.guide_str, part.smart_skipped) == (
        Decimal("0.07"), Decimal("0.1000"), 5, "")
    set_lot.refresh_from_db()
    assert set_lot.smart_price < set_lot.price
    client.force_login(django_user_model.objects.create_user("y", password="x", is_staff=True))
    url = reverse("inventory:list")

    def pks(**params):
        return {lot.pk for lot in client.get(url, params).context["rows"]}

    assert pks(smart="higher") == {part.pk} and pks(smart="lower") == {set_lot.pk}
    assert pks(smart="higher", smart_pct="40") == {part.pk} and pks(smart="higher", smart_pct="41") == set()
    assert pks(smart="none") == set() and pks(smart="same") == set()
    assert pks(str_min=50) == {set_lot.pk} and pks(str_max=10) == {part.pk}
    assert [lot.pk for lot in client.get(url, {"sort": "smart_diff"}).context["rows"]] == [part.pk, set_lot.pk]
    assert [lot.pk for lot in client.get(url, {"sort": "str"}).context["rows"]] == [set_lot.pk, part.pk]
    # sold out: the suggestion goes
    part.batches.update(quantity_remaining=0)
    repricing.store_all()
    part.refresh_from_db()
    assert part.smart_price is None and part.smart_at is None


def test_list_keeps_the_stored_smart_price_in_step(client, django_user_model, stock):
    part = stock["part"]
    guide(part, sold_qty=600, stock_qty=12000, avg="0.10")
    client.force_login(django_user_model.objects.create_user("y", password="x", is_staff=True))
    client.get(reverse("inventory:list"))  # the default columns show the smart price
    part.refresh_from_db()
    assert part.smart_price == Decimal("0.07")
