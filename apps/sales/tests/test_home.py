from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from apps.sales.models import OrderLine, SalesOrder


def test_home_shows_menus_numbers_status_and_news(client, django_user_model, stock, bl_channel):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True))
    order = SalesOrder.objects.create(number=808, channel=bl_channel, channel_order_ref="1", ordered_at=timezone.now(),
                                      status="to_pick")
    OrderLine.objects.create(order=order, lot=stock["part"], quantity=2, unit_price=Decimal("1"))
    page = client.get("/")
    html = page.content.decode()
    assert page.status_code == 200 and page.context["to_pick"] == 1 and page.context["today"] == 1
    for url in (reverse("sales:orders"), reverse("sales:picker"), reverse("inventory:list"), reverse("inventory:add"),
                reverse("inventory:purchases"), reverse("inventory:pricing"), reverse("sales:status"),
                reverse("sales:settings"), reverse("admin:index"), reverse("sales:order", args=[order.pk])):
        assert f'href="{url}' in html
    assert "Storefront" in html and "Insight" in html and "What's new" in html and "BrickLink" in html
    assert page.context["stock"]["units"] > 0
    assert f'class="brand" href="{reverse("home")}"' in html


def test_home_needs_login(client):
    assert client.get("/").status_code == 302
