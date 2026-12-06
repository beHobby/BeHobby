"""Lot History tab (Yves, 6 Dec): who did each change, filter by type and dates."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.inventory.models import LotChange, LotPriceHistory
from apps.inventory.services import update_lot


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client, user


def test_manual_changes_show_who_and_filters_work(stock, staff):
    client, user = staff
    lot = stock["part"]
    update_lot(lot, price=Decimal("0.07"), user=user, remarks="check colour", sale_percent=Decimal("10"))
    LotPriceHistory.objects.create(lot=lot, old_price=Decimal("0.07"), new_price=Decimal("0.06"), source="repricing:1")
    assert set(LotChange.objects.filter(lot=lot).values_list("field", flat=True)) == {"remarks", "sale_percent"}

    url = reverse("inventory:lot", args=[lot.pk])
    html = client.get(url).content.decode()
    assert "<b>yves</b>" in html and "automatic" in html and "htype t-details" in html

    html = client.get(url, {"h": "price"}).content.decode()
    assert "€0.07" in html and "was check colour" not in html and "htype t-details" not in html

    old = timezone.now() - timedelta(days=40)
    LotChange.objects.filter(lot=lot).update(at=old)
    html = client.get(url, {"h": "details", "from": (timezone.now() - timedelta(days=7)).date().isoformat()}).content.decode()
    assert "Nothing matches these filters" in html
