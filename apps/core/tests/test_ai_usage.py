"""Every Claude read is logged per shop with its tokens and cost; Settings › Billing shows the month totals."""

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.core import ai_usage
from apps.core.models import AiUsage, FxRate
from apps.purchasing import invoice_reader
from apps.purchasing.models import Purchase

INVOICE = {"supplier": "LEGO", "invoice_no": "A1", "order_no": None, "invoice_date": "2026-11-20", "currency": "EUR",
           "goods_total_excl_vat": 10.0, "shipping_excl_vat": None, "fees_excl_vat": None, "vat_rate": 21,
           "lines": [{"description": "Venator", "item_type": "S", "set_number": "75367", "item_no": None, "ean": None,
                      "colour": None, "quantity": 1, "unit_price_excl_vat": 10.0}]}


class FakeClient:
    def __init__(self, stop="end_turn", model="claude-opus-5-5", text=None):
        usage = SimpleNamespace(input_tokens=12_000, output_tokens=1_500, cache_read_input_tokens=0,
                                cache_creation_input_tokens=0)
        message = SimpleNamespace(stop_reason=stop, model=model, usage=usage,
                                  content=[SimpleNamespace(type="text", text=text or json.dumps(INVOICE))])
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: message))


def test_prices_come_from_the_admin_table(db):
    from apps.core.models import AiPrice

    assert AiPrice.objects.get(model="claude-opus-5-5").is_default  # seeded by the migration
    AiPrice.objects.filter(model="claude-opus-5-5").update(input_per_m=3, output_per_m=15)
    assert ai_usage.cost_usd("claude-opus-5-5", 1_000_000, 100_000)[0] == Decimal("4.5")
    assert ai_usage.cost_usd("brand-new-model", 1_000_000, 0) == (Decimal("3"), False)  # default row


def test_shops_pay_the_selling_price(db):
    from apps.core.models import AiPrice

    assert ai_usage.charge_eur("claude-opus-5-5", 1_000_000, 100_000) is None  # no selling price yet: not charged
    AiPrice.objects.filter(model="claude-opus-5-5").update(sell_input_per_m=6, sell_output_per_m=30)
    out = invoice_reader.read("inv.pdf", b"%PDF", client=FakeClient())
    assert AiUsage.objects.get(pk=out["_usage_id"]).charge_eur == Decimal("0.117")  # 12k x 6 + 1.5k x 30


def test_cost_uses_the_model_that_answered(db):
    assert ai_usage.cost_usd("claude-opus-5-5", 1_000_000, 100_000)[0] == Decimal("6")  # 4 + 20/10
    assert ai_usage.cost_usd("claude-opus-5", 1_000_000, 0)[0] == Decimal("5")  # not priced as Opus 5.5
    assert ai_usage.cost_usd("some-new-model", 1_000_000, 0) == (Decimal("4"), False)


def test_a_read_is_logged_with_tokens_and_cost(db):
    FxRate.objects.create(currency="USD", date=date(2026, 1, 1), rate_to_eur=Decimal("0.9"))
    out = invoice_reader.read("inv.pdf", b"%PDF", client=FakeClient())
    row = AiUsage.objects.get(pk=out["_usage_id"])
    assert (row.feature, row.model, row.input_tokens, row.output_tokens, row.ok) == \
           ("invoice", "claude-opus-5-5", 12_000, 1_500, True)
    assert row.cost_usd == Decimal("0.078") and row.cost_eur == Decimal("0.0702")  # 12k x $4 + 1.5k x $20


def test_a_failed_read_is_logged_too(db):
    with pytest.raises(invoice_reader.InvoiceError):
        invoice_reader.read("inv.pdf", b"%PDF", client=FakeClient(stop="refusal"))
    with pytest.raises(invoice_reader.InvoiceError):
        invoice_reader.read("inv.pdf", b"%PDF", client=FakeClient(text="not json"))
    assert list(AiUsage.objects.values_list("ok", flat=True)) == [False, False]
    assert AiUsage.objects.first().cost_eur is None  # no USD rate known: euros left empty, dollars kept


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_the_purchase_is_linked_and_the_month_shown(staff, monkeypatch):
    from apps.catalog.models import CatalogItem, Color

    Color.objects.get_or_create(id=0, defaults={"name": "(Not Applicable)"})
    CatalogItem.objects.create(item_type="S", number="75367-1", name="Venator")
    real = invoice_reader.read
    monkeypatch.setattr(invoice_reader, "read", lambda name, data, **kw: real(name, data, client=FakeClient(), **kw))
    staff.post(reverse("inventory:add"), {"invoice": SimpleUploadedFile("inv.pdf", b"%PDF")})
    row = AiUsage.objects.get()
    assert row.purchase == Purchase.objects.get() and row.user.username == "yves" and row.shop is not None
    page = staff.get(reverse("sales:billing"))
    month = page.context["ai"][0]
    assert len(page.context["ai"]) == 12 and page.context["recent"][0] == row
    assert month["reads"] == 1 and month["usd"] == Decimal("0.078") and month["avg_usd"] == Decimal("0.078")
    assert b"AI use" in page.content
