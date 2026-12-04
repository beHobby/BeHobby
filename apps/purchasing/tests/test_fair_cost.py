"""Fair cost per piece: extra costs, foreign currency, the spread key, and a preview before costs in stock change."""

from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.core.models import FxRate
from apps.inventory.models import CostAdjustment, StockBatch
from apps.purchasing import landed
from apps.purchasing.brickstore import add_receipt, draft_purchase_from_bsx, parse_bsx
from apps.purchasing.models import Purchase, PurchaseCost
from apps.purchasing.posting import PostingError, post_receipt
from apps.purchasing.tests.test_brickstore import BSX

PARTS = BSX.split(b"<Item><ItemID>10300-1")[0] + b"</Inventory></BrickStoreXML>"  # 50 x 3001, paid 0.02, sells 0.06
SETS = BSX.replace(BSX[BSX.index(b"<Item><ItemID>3001"):BSX.index(b"<Item><ItemID>10300-1")], b"")  # 2 x 10300-1 at 120


def _batch_total(purchase):
    return sum(b.unit_cost * b.quantity_received for b in StockBatch.objects.filter(purchase_line__purchase=purchase))


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_shipping_is_spread_over_every_piece_by_selling_price(db):
    purchase = draft_purchase_from_bsx(parse_bsx(BSX))  # paid 50 x 0.02 + 2 x 120 = 241
    PurchaseCost.objects.create(purchase=purchase, kind="shipping", amount=Decimal("12"))
    plan = landed.compute(purchase)
    assert not plan.problems and plan.extras_eur == Decimal(12)
    costs = {c.line.item.number: c for c in plan.lines}
    assert costs["3001"].cost > Decimal("0.02") and costs["10300-1"].cost > Decimal(120)
    assert costs["10300-1"].extra > costs["3001"].extra * 1000  # a set carries far more than a 1x brick
    post_receipt(purchase, None)
    assert abs(_batch_total(purchase) - Decimal(253)) < Decimal("0.01")


def test_an_extra_cost_on_one_receipt_stays_on_that_receipt(db):
    purchase = draft_purchase_from_bsx(parse_bsx(PARTS))
    add_receipt(purchase, parse_bsx(SETS))
    PurchaseCost.objects.create(purchase=purchase, kind="customs", amount=Decimal("10"), receipt_no=2)
    costs = {c.line.item.number: c for c in landed.compute(purchase).lines}
    assert costs["3001"].cost == Decimal("0.02")
    assert costs["10300-1"].cost == Decimal(125)


def test_foreign_currency_uses_the_ecb_rate_of_the_purchase_date(db):
    FxRate.objects.create(date=date(2026, 11, 2), currency="USD", rate_to_eur=Decimal("0.9"))
    purchase = draft_purchase_from_bsx(parse_bsx(SETS), purchase_date=date(2026, 11, 3))
    purchase.currency = "USD"
    purchase.save()
    plan = landed.compute(purchase)
    assert plan.rate == Decimal("0.9") and plan.rate_note == "ECB 03/11/2026"
    assert plan.lines[0].cost == Decimal(108)  # $120 x 0.9
    purchase.fx_rate = Decimal("0.95")  # typed rate wins
    purchase.save()
    assert landed.compute(purchase).lines[0].cost == Decimal(114)


def test_foreign_currency_without_a_rate_blocks_putting_in_stock(db):
    purchase = draft_purchase_from_bsx(parse_bsx(SETS), purchase_date=date(2026, 11, 3))
    purchase.currency = "GBP"
    purchase.save()
    with pytest.raises(PostingError, match="No ECB rate"):
        post_receipt(purchase, None)


def test_spread_by_weight_needs_weights(db):
    purchase = draft_purchase_from_bsx(parse_bsx(BSX))
    purchase.cost_spread = "weight"
    purchase.save()
    PurchaseCost.objects.create(purchase=purchase, amount=Decimal("10"))
    plan = landed.compute(purchase)
    assert plan.problems and "No weight" in plan.problems[0]
    for line in purchase.lines.select_related("item"):
        line.item.weight_g = Decimal("2.3") if line.item.number == "3001" else Decimal("1000")
        line.item.save()
    plan = landed.compute(purchase)  # 50 x 2.3 g = 115 g vs 2 kg of sets
    assert not plan.problems
    parts = next(c for c in plan.lines if c.line.item.number == "3001")
    assert parts.extra == Decimal("0.0109")  # 10 x 115 / 2115 / 50


def test_invoice_share_and_extra_costs_together(db):
    no_cost = BSX.replace(b"<Cost>0.02</Cost>", b"").replace(b"<Cost>120</Cost>", b"")
    purchase = draft_purchase_from_bsx(parse_bsx(no_cost), invoice_total=Decimal("200"))
    PurchaseCost.objects.create(purchase=purchase, kind="fee", amount=Decimal("5"))
    plan = landed.compute(purchase)
    assert all(c.spread for c in plan.lines) and abs(plan.goods - Decimal(200)) < Decimal("0.01")
    assert abs(plan.total_eur - Decimal(205)) < Decimal("0.01")


def test_a_late_receipt_shares_the_shipping_and_the_change_is_logged(db):
    purchase = draft_purchase_from_bsx(parse_bsx(PARTS))
    PurchaseCost.objects.create(purchase=purchase, kind="shipping", amount=Decimal("5"))
    post_receipt(purchase, 1)  # 50 parts carry all 5 euro: 0.02 + 0.10
    assert StockBatch.objects.get().unit_cost == Decimal("0.12")
    purchase.refresh_from_db()
    add_receipt(purchase, parse_bsx(SETS))
    post_receipt(purchase, 2)
    part = StockBatch.objects.get(lot__item__number="3001")
    assert part.unit_cost == Decimal("0.0209")  # the sets now carry most of the shipping
    assert CostAdjustment.objects.filter(batch=part, reason=landed.AUTO_REASON).exists()
    assert abs(_batch_total(purchase) - Decimal(246)) < Decimal("0.01")


def test_adding_shipping_after_stock_shows_the_effect_first(staff, db):
    purchase = draft_purchase_from_bsx(parse_bsx(BSX), supplier_name="Brick fair")
    post_receipt(purchase, None)
    url = reverse("inventory:purchase", args=[purchase.pk])
    assert staff.get(url).status_code == 200
    form = {"action": "save", "supplier": "Brick fair", "currency": "EUR", "xnew_kind": "shipping",
            "xnew_amount": "12", "xnew_receipt": ""}
    page = staff.post(url, form)
    assert page.status_code == 200 and len(page.context["changes"]) == 2  # preview, nothing saved
    assert b"check the cost change" in page.content
    assert not PurchaseCost.objects.exists()
    keep = dict(page.context["keep"])
    staff.post(url, {**keep, "change_reason": "PostNL invoice came later"})
    assert PurchaseCost.objects.get().amount == Decimal(12)
    assert CostAdjustment.objects.filter(reason="PostNL invoice came later").count() == 2
    assert abs(_batch_total(purchase) - Decimal(253)) < Decimal("0.01")
    page = staff.get(url)
    assert page.status_code == 200 and b"Extra costs" in page.content


def test_page_saves_currency_key_and_extra_costs(staff, db):
    purchase = draft_purchase_from_bsx(parse_bsx(BSX))
    url = reverse("inventory:purchase", args=[purchase.pk])
    staff.post(url, {"action": "save", "currency": "usd", "fx_rate": "0.9", "cost_spread": "equal",
                     "xnew_kind": "fee", "xnew_amount": "3", "xnew_description": "PayPal", "xnew_receipt": "1"})
    purchase.refresh_from_db()
    assert (purchase.currency, purchase.fx_rate, purchase.cost_spread) == ("USD", Decimal("0.9"), "equal")
    fee = PurchaseCost.objects.get()
    assert (fee.kind, fee.description, fee.receipt_no) == ("fee", "PayPal", 1)
    staff.post(url, {"action": "save", "currency": "USD", "fx_rate": "0.9", f"x{fee.pk}_amount": "3", f"x{fee.pk}_del": "1"})
    assert not PurchaseCost.objects.exists()
    assert purchase.lines.filter(unit_cost__isnull=False).count() == 2
    assert Purchase.objects.get().status == Purchase.Status.DRAFT
