"""Counter Desk (Yves 5 Dec): a till; nothing is reserved until Create order."""

from decimal import Decimal

import pytest
from django.urls import reverse

from apps.catalog.models import CatalogItem
from apps.channels.models import Channel, Listing, SyncOutbox
from apps.sales import counter
from apps.sales.models import OrderLineCost, SalesOrder


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_basket_reserves_nothing_and_create_order_takes_fifo(stock, staff, django_user_model,
                                                             django_capture_on_commit_callbacks):
    bl = Channel.objects.create(kind=Channel.Kind.BRICKLINK, name="BrickLink", mode=Channel.Mode.LIVE)
    Listing.objects.create(lot=stock["set"], channel=bl, external_id="1", pushed_quantity=3,
                           pushed_price=Decimal("499.99"))
    page = staff.get(reverse("sales:counter"), {"q": "75367"}).content.decode()
    assert "Venator" in page and "€499.99" in page
    staff.post(reverse("sales:counter") + "?q=75367", {"action": f"add:{stock['set'].pk}", f"n{stock['set'].pk}": "2"})
    assert stock["set"].quantity == 3  # nothing reserved
    basket = counter.basket_for(django_user_model.objects.get(username="yves"))
    line = basket.lines.get()
    page = staff.get(reverse("sales:counter")).content.decode()
    assert "Create order · €999.98" in page and "profit" in page
    # a price changed at the counter
    staff.post(reverse("sales:counter"), {"action": "save", f"q{line.pk}": "2", f"p{line.pk}": "450"})
    with django_capture_on_commit_callbacks(execute=True):
        resp = staff.post(reverse("sales:counter"), {"action": "create", "payment": "card"}, follow=True)
    order = SalesOrder.objects.get(channel__name="Counter Desk")
    assert order.grand_total == Decimal("900") and order.status == SalesOrder.Status.COMPLETED
    assert order.shipping_method == "Pick up" and order.payment_method == "Card" and order.paid_amount == Decimal("900")
    assert stock["set"].quantity == 1
    assert sorted(c.unit_cost for c in OrderLineCost.objects.all()) == [Decimal("300"), Decimal("320")]  # FIFO
    assert SyncOutbox.objects.get(listing__channel=bl).quantity == 1  # BrickLink gets the new quantity
    assert f"#{order.number}" in resp.content.decode()
    assert basket.lines.count() == 0  # the till starts again on a walk-in customer


def test_create_order_stops_when_sold_online_meanwhile(stock, staff, django_user_model):
    user = django_user_model.objects.get(username="yves")
    basket = counter.basket_for(user)
    counter.add(basket, stock["part"], 120)
    resp = staff.post(reverse("sales:counter"), {"action": "create", "payment": "cash"}, follow=True)
    assert "Not enough in stock" in resp.content.decode()
    assert not SalesOrder.objects.exists() and stock["part"].quantity == 100
    assert "Only 100 left in stock" in resp.content.decode()


def test_ean_scan_finds_the_set(stock):
    CatalogItem.objects.filter(number="75367-1").update(ean="5702017421384")
    assert [l.pk for l in counter.find_lots("5702017421384")] == [stock["set"].pk]
    assert counter.find_lots("3001 black")[0].pk == stock["part"].pk


def test_counter_price_follows_marketplace_pricing(stock):
    from apps.channels import pricing

    ch = counter.channel()
    pricing.set_percentages({ch.pk: "90"})
    assert counter.counter_price(stock["set"]) == Decimal("449.99")


def test_photo_search_on_counter_desk(staff, db):
    page = staff.get(reverse("sales:counter")).content.decode()
    assert 'id="openscan"' in page and "Photo search" in page and "counterMode = true" in page
    assert "listUrl = '/orders/counter/'" in page  # matches open the Counter Desk search, not the stock list


def test_add_from_inventory_tiles_and_dialog(stock, staff, django_user_model):
    """Like Bricqer's Storefront picker: picture tiles with filters; the dialog sets quantity, price and comment."""
    page = staff.get(reverse("sales:counter")).content.decode()
    assert page.count('data-lot=') == 2 and "Add item to basket" in page
    page = staff.get(reverse("sales:counter"), {"type": "P"}).content.decode()
    assert page.count('data-lot=') == 1 and 'data-item="Part 3001"' in page and "Black" in page
    staff.post(reverse("sales:counter") + "?type=P", {"action": f"add:{stock['part'].pk}", "qty": "12",
                                                     "price": "0,04", "comment": "loose"})
    line = counter.basket_for(django_user_model.objects.get(username="yves")).lines.get()
    assert (line.quantity, line.unit_price, line.comment) == (12, Decimal("0.04"), "loose")
    page = staff.get(reverse("sales:counter"), {"type": "P"}).content.decode()
    assert "12 in basket" in page
    staff.post(reverse("sales:counter"), {"action": "create", "payment": "cash"})
    assert SalesOrder.objects.get().lines.get().description == "Brick 2 x 4 · loose"


def test_counter_desk_lists_parts_before_sets(stock, staff):
    """Yves: the most used types first, Parts, Minifigs, Instructions, Sets, Gear, Books."""
    from django.http import QueryDict

    _, qs = counter.browse(QueryDict(""))
    types = [l.item.item_type for l in qs]
    assert types.index("P") < types.index("S")
    html = staff.get(reverse("sales:counter")).content.decode()
    assert html.index('<option value="S"') < html.index('<option value="P"')  # the type filter keeps its order
