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
                reverse("inventory:purchases"), reverse("sales:status"),
                reverse("sales:settings"), reverse("admin:index"), reverse("sales:order", args=[order.pk])):
        assert f'href="{url}' in html
    assert "Counter Desk" in html and "<b>Storefront</b>" not in html and "Insight" in html and "What's new" in html and "BrickLink" in html
    assert page.context["stock"]["units"] > 0
    assert f'class="brand" href="{reverse("home")}"' in html


def test_home_needs_login(client):
    assert client.get("/").status_code == 302


def test_price_formula_is_a_settings_tab(client, django_user_model, stock):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True))
    settings_html = client.get(reverse("sales:settings")).content.decode()
    pricing_html = client.get(reverse("inventory:pricing")).content.decode()
    for html in (settings_html, pricing_html):
        assert "My preferences" in html and "Marketplace pricing" in html and f'href="{reverse("inventory:pricing")}"' in html
    assert 'data-tab="formula" class="on"' in pricing_html and 'data-tab="prefs" class="on"' in settings_html
    assert "<b>Price formula</b>" not in client.get("/").content.decode()  # no menu tile of its own
    stock_html = client.get(reverse("inventory:list")).content.decode()
    assert f'href="{reverse("inventory:pricing")}"' not in stock_html.split('class="subnav"')[1].split("</nav>")[0]


def test_shop_logo_and_details(client, django_user_model, stock):
    import io

    from PIL import Image
    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.core.models import ShopProfile

    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True))
    assert "Add your shop's logo" in client.get("/").content.decode()
    buf = io.BytesIO()
    Image.new("RGB", (1600, 400), "yellow").save(buf, "JPEG")
    logo = SimpleUploadedFile("logo.jpg", buf.getvalue(), content_type="image/jpeg")
    resp = client.post(reverse("sales:settings"), {"action": "shop", "name": "BeHobby", "email": "info@example.com",
                                                   "website": "behobby.com", "vat_number": "be0123456789",
                                                   "street": "Kerkstraat 1", "postcode": "2000", "city": "Antwerpen",
                                                   "country": "be", "logo": logo})
    assert resp.status_code == 302 and resp["Location"].endswith("#shop")
    shop = ShopProfile.current()
    assert (shop.website, shop.vat_number, shop.country) == ("https://behobby.com", "BE0123456789", "BE")
    img = Image.open(io.BytesIO(bytes(shop.logo)))
    assert img.format == "PNG" and img.size == (800, 200)  # shrunk to fit 800 x 300
    html = client.get("/").content.decode()
    assert f'src="{reverse("shop_logo")}?v=' in html and "Add your shop's logo" not in html
    assert client.get(reverse("shop_logo"))["Content-Type"] == "image/png"
    assert 'value="Kerkstraat 1"' in client.get(reverse("sales:settings")).content.decode()
    # not an image: refused, the old logo stays
    client.post(reverse("sales:settings"), {"action": "shop", "name": "BeHobby",
                                            "logo": SimpleUploadedFile("x.png", b"<svg></svg>")})
    assert ShopProfile.current().logo
    # a bad e-mail is refused
    client.post(reverse("sales:settings"), {"action": "shop", "name": "X", "email": "not-an-email"})
    assert ShopProfile.current().name == "BeHobby"
    client.post(reverse("sales:settings"), {"action": "shop", "name": "BeHobby", "remove_logo": "1"})
    assert not ShopProfile.current().logo and client.get(reverse("shop_logo")).status_code == 404
