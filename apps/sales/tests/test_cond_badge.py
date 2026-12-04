from apps.sales.templatetags.sales_tags import cond


def test_one_condition_pictogram_for_codes_and_words():
    assert cond("N") == cond("New") == cond("new") == '<span class="cond N" title="New">N</span>'
    assert cond("U") == cond("Used") == '<span class="cond U" title="Used">U</span>'
    assert cond("") == cond(None) == cond("X") == ""


def test_amounts_always_show_currency_and_vat():
    from decimal import Decimal
    from types import SimpleNamespace

    from apps.sales.templatetags.sales_tags import money, vat_label

    assert money(Decimal("12.5")) == "€12.50"
    assert money("3", "USD") == "$3.00"
    assert money(Decimal("-1.2"), "EUR") == "−€1.20"
    assert money(7, "CHF") == "7.00 CHF"
    assert "incl. VAT" in vat_label(SimpleNamespace(vat_treatment="standard"))
    assert "excl. VAT" in vat_label(SimpleNamespace(vat_treatment="outside_eu"))
