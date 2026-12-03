import pytest

from apps.core.models import Country

pytestmark = pytest.mark.django_db


def test_french_overseas_departments_are_outside_the_eu_vat_area():
    fr = Country.objects.get(code="FR")  # seeded with the EU countries
    assert fr.in_eu_vat_area("75001")
    assert not fr.in_eu_vat_area("97300")
