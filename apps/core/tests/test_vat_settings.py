from datetime import datetime, timezone
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.core import vat
from apps.core.models import Country, ShopProfile
from apps.sales.models import Address, SalesOrder


@pytest.fixture
def staff(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True))
    return client


def order(channel, n, country, total, postcode="1000", status=SalesOrder.Status.SHIPPED, year=2026):
    addr = Address.objects.create(name="Buyer", line1="Street 1", postal_code=postcode, city="City",
                                  country=Country.objects.get(code=country))
    return SalesOrder.objects.create(number=n, channel=channel, channel_order_ref=str(n), shipping_address=addr,
                                     ordered_at=datetime(year, 6, 1, tzinfo=timezone.utc), status=status,
                                     grand_total=Decimal(total))


def test_eu_countries_are_there(db):
    assert Country.objects.filter(is_eu=True).count() == 27
    de = Country.objects.get(code="DE")
    assert (de.name, de.label_name, de.standard_vat_rate) == ("Germany", "Deutschland", Decimal(19))
    assert not Country.objects.get(code="ES").in_eu_vat_area("35001")  # Canary Islands


def test_update_rates_with_and_without_oss(db):
    ShopProfile.objects.create(country="BE")
    vat.update_rates(oss=False)
    assert vat.rate_for("DE") == 21 and vat.rate_for("BE") == 21 and vat.rate_for("US") == 0
    assert vat.rate_for("ES", "35001") == 0
    vat.update_rates(oss=True)
    assert vat.rate_for("DE") == 19 and vat.rate_for("FI") == Decimal("25.5") and vat.rate_for("BE") == 21
    assert vat.rate_for("XX") == 21  # unknown: the shop's own


def test_oss_sales_count_other_eu_consumers_only(db, bl_channel):
    ShopProfile.objects.create(country="BE")
    order(bl_channel, 1, "DE", "121.00")
    order(bl_channel, 2, "NL", "242.00")
    order(bl_channel, 3, "BE", "1210.00")  # home country
    order(bl_channel, 4, "US", "1210.00")  # outside the EU
    order(bl_channel, 5, "ES", "1210.00", postcode="35001")  # Canary Islands
    order(bl_channel, 6, "DE", "1210.00", status=SalesOrder.Status.CANCELLED)
    order(bl_channel, 7, "DE", "1210.00", year=2025)
    s = vat.oss_sales(2026)
    assert s["total"] == Decimal("300.00") and s["by_country"] == [("NL", Decimal("200.00")), ("DE", Decimal("100.00"))]


def test_vat_tab_and_status_warning(staff, db, bl_channel):
    from apps.channels.status import problems

    ShopProfile.objects.create(country="BE")
    page = staff.get(reverse("sales:settings")).content.decode()
    assert "EU One-Stop Shop" in page and "Deutschland" in page
    staff.post(reverse("sales:settings"), {"action": "oss", "oss_registered": "1", "update_rates": "1"})
    assert ShopProfile.current().oss_registered and Country.objects.get(code="DE").vat_rate == 19
    staff.post(reverse("sales:settings"), {"action": "vat_countries", "rate_DE": "7", "ms_DE": "1",
                                           "label_DE": "Allemagne"})
    de = Country.objects.get(code="DE")
    assert (de.vat_rate, de.margin_scheme, de.label_name) == (7, True, "Allemagne")

    staff.post(reverse("sales:settings"), {"action": "oss"})  # not registered
    from django.utils import timezone as tz

    order(bl_channel, 10, "FR", "10285.00", year=tz.now().year)  # 8,500 excl. VAT: 85%
    p = {x.key: x for x in problems([], [])}
    assert p["oss_limit"].level == "warn" and "85%" in p["oss_limit"].title
    ShopProfile.objects.update(oss_registered=True)
    assert "oss_limit" not in {x.key for x in problems([], [])}


@pytest.mark.django_db
def test_every_country_is_there_and_the_rest_sits_behind_a_link(staff):
    assert Country.objects.count() >= 249
    assert Country.objects.get(code="JP").vat_rate == 0  # outside the EU: no VAT
    assert Country.objects.get(code="BR").name == "Brazil"
    assert vat.rate_for("BR") == 0
    html = staff.get(reverse("sales:settings")).content.decode()
    assert 'id="morecountries" hidden' in html and "Show all countries" in html
    assert html.index("Germany") < html.index('id="morecountries"') < html.index("Brazil")
