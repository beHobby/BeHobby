"""Supplier invoices read with Claude (faked here): lines matched by EAN or set number, checked before adding."""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.catalog.models import CatalogItem, Color
from apps.purchasing import invoice_reader
from apps.purchasing.models import Purchase, PurchaseCost

INVOICE = {
    "supplier": "LEGO System A/S", "invoice_no": "INV-77", "order_no": "T123", "invoice_date": "2026-11-20",
    "currency": "EUR", "goods_total_excl_vat": 300.0, "shipping_excl_vat": 8.26, "fees_excl_vat": None,
    "vat_rate": 21,
    "lines": [
        {"description": "LEGO Star Wars Venator", "item_type": "S", "set_number": "75367", "item_no": None,
         "ean": None, "colour": None, "quantity": 1, "unit_price_excl_vat": 260.0},
        {"description": "Christmas Tree", "item_type": "", "set_number": None, "item_no": None,
         "ean": "5702017583235", "colour": None, "quantity": 2, "unit_price_excl_vat": 20.0},
        {"description": "Mystery gift", "item_type": "", "set_number": None, "item_no": None,
         "ean": None, "colour": None, "quantity": 1, "unit_price_excl_vat": 0},
    ],
}


class FakeClient:
    def __init__(self, payload, stop="end_turn"):
        self.calls = []
        text = json.dumps(payload)
        message = SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="thinking"),
                                                             SimpleNamespace(type="text", text=text)])
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: self.calls.append(kw) or message))


@pytest.fixture
def catalog(db):
    Color.objects.get_or_create(id=0, defaults={"name": "(Not Applicable)"})
    CatalogItem.objects.create(item_type="S", number="75367-1", name="Venator")
    CatalogItem.objects.create(item_type="S", number="40777-1", name="Christmas Tree", ean="5702017583235")


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_read_sends_the_pdf_and_asks_for_json(db):
    client = FakeClient(INVOICE)
    out = invoice_reader.read("f.pdf", b"%PDF-1.7 ...", client=client)
    assert out["invoice_no"] == "INV-77"
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["output_config"]["format"]["type"] == "json_schema"
    assert call["messages"][0]["content"][0]["type"] == "document"


def test_read_refuses_other_files_and_missing_key(db, monkeypatch):
    with pytest.raises(invoice_reader.InvoiceError, match="PDF or a photo"):
        invoice_reader.read("x.docx", b"PK..", client=FakeClient(INVOICE))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(invoice_reader.InvoiceError, match="API key"):
        invoice_reader.read("x.pdf", b"%PDF")
    with pytest.raises(invoice_reader.InvoiceError, match="declined"):
        invoice_reader.read("x.pdf", b"%PDF", client=FakeClient(INVOICE, stop="refusal"))


def test_add_stock_from_an_invoice_checks_the_lines(staff, catalog, monkeypatch):
    monkeypatch.setattr(invoice_reader, "read", lambda name, data, client=None, **kw: INVOICE)
    page = staff.post(reverse("inventory:add"), {"invoice": SimpleUploadedFile("inv.pdf", b"%PDF")})
    assert page.status_code == 200 and page.context["bad"] == 1  # the gift is unknown
    p = Purchase.objects.get()
    assert (p.supplier.name, p.invoice_no, p.supplier_order_no, str(p.purchase_date), p.invoice_total) == \
           ("LEGO System A/S", "INV-77", "T123", "2026-11-20", Decimal(300))
    assert PurchaseCost.objects.get().amount == Decimal("8.26")
    rows = page.context["rows"]
    assert rows[0].row.number == "75367-1" and rows[1].row.number == "40777-1"  # by set number and by EAN
    url = reverse("inventory:purchase", args=[p.pk])
    staff.post(url, {"action": "sheetfix", "rows": page.context["rows_json"], "skip2": "1"})
    assert sorted(p.lines.values_list("item__number", "quantity", "price_paid")) == [
        ("40777-1", 2, Decimal(20)), ("75367-1", 1, Decimal(260))]
