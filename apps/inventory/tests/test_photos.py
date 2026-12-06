"""Own lot pictures (Yves, 6 Dec): upload on the lot page, main picture everywhere, sent where the platform allows."""

import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from apps.channels import photos as channel_photos
from apps.channels.models import Channel, Listing
from apps.inventory import photos
from apps.inventory.models import LotPhoto


def _png(w=2400, h=1800, color=(200, 30, 30)):
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, "PNG")
    return SimpleUploadedFile("brick.png", out.getvalue(), content_type="image/png")


@pytest.fixture
def staff(client, django_user_model):
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    return client


def test_upload_keeps_catalogue_picture_as_main_until_chosen(stock, staff):
    lot = stock["part"]
    url = reverse("inventory:lot", args=[lot.pk])
    r = staff.post(url, {"action": "photo_add", "tab": "pictures", "photos": [_png(), _png(color=(0, 0, 200))]})
    assert r.status_code == 302 and r["Location"].endswith("#pictures")
    first, second = LotPhoto.objects.filter(lot=lot)
    assert (first.width, first.height) == (1600, 1200) and first.position == 0
    assert max(Image.open(io.BytesIO(bytes(first.thumb))).size) == 400
    bl = Image.open(io.BytesIO(photos.for_bricklink(first)))
    assert bl.size == (800, 600)

    lot.refresh_from_db()
    assert photos.main(lot) is None  # Yves: extra pictures; the catalogue picture stays main
    thumb = reverse("inventory:photo", args=[second.pk, "thumb"])
    assert thumb not in staff.get(reverse("inventory:list")).content.decode()

    staff.post(url, {"action": f"photo_main:{second.pk}"})
    lot.refresh_from_db()
    assert photos.main(lot).pk == second.pk
    assert thumb in staff.get(reverse("inventory:list")).content.decode()  # chosen: replaces it on the stock list
    assert staff.get(reverse("inventory:photo", args=[second.pk, "thumb"])).status_code == 200

    staff.post(url, {"action": "photo_catalogue"})
    lot.refresh_from_db()
    assert lot.main_photo_id is None

    staff.post(url, {"action": f"photo_main:{second.pk}"})
    staff.post(url, {"action": f"photo_delete:{second.pk}"})
    lot.refresh_from_db()
    assert list(lot.photos.values_list("pk", "position")) == [(first.pk, 0)] and lot.main_photo_id is None


def test_not_a_picture_is_refused(stock, staff):
    lot = stock["part"]
    bad = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
    staff.post(reverse("inventory:lot", args=[lot.pk]), {"action": "photo_add", "photos": [bad]})
    assert not lot.photos.exists()


def test_public_link_needs_no_login(stock, client):
    p = photos.add(stock["part"], _png())
    assert client.get(reverse("inventory:photo", args=[p.pk, "full"])).status_code == 302  # BeSync screens: login
    r = client.get(reverse("inventory:photo_public", args=[p.token]))
    assert r.status_code == 200 and r["Content-Type"] == "image/jpeg"
    assert client.get(reverse("inventory:photo_public", args=["wrong"])).status_code == 404


class FakeWoo:
    def __init__(self):
        self.sent = []

    def set_picture(self, external_id, url, alt=""):
        self.sent.append((external_id, url))


def test_main_picture_goes_to_woocommerce_once(stock, staff):
    lot = stock["part"]
    woo = Channel.objects.create(name="behobby.com", kind=Channel.Kind.WOOCOMMERCE, mode=Channel.Mode.LIVE)
    bl = Channel.objects.create(name="BrickLink", kind=Channel.Kind.BRICKLINK, mode=Channel.Mode.LIVE)
    Listing.objects.create(lot=lot, channel=woo, external_id="10:11")
    p = photos.add(lot, _png())
    staff.post(reverse("inventory:lot", args=[lot.pk]),
               {"action": "photo_channels", "send": [str(woo.pk), str(bl.pk)], "done": []})
    lot.refresh_from_db()
    assert lot.photo_channels == sorted([woo.pk, bl.pk])

    fake = FakeWoo()
    assert channel_photos.push_pending(woo, fake)["sent"] == 0  # no own main picture chosen: nothing sent
    photos.make_main(p)
    lot.refresh_from_db()

    states = {t["channel"].pk: t for t in channel_photos.targets(lot)}
    assert states[bl.pk]["state"] == "To upload by hand" and not states[bl.pk]["auto"]
    assert states[woo.pk]["auto"]

    assert channel_photos.push_pending(woo, fake)["sent"] == 1
    assert fake.sent == [("10:11", photos.public_url(p))]
    assert channel_photos.push_pending(woo, fake)["sent"] == 0  # unchanged: not sent again
    assert channel_photos.push_pending(bl, fake)["sent"] == 0  # BrickLink: by hand only
    assert {t["channel"].pk: t["state"] for t in channel_photos.targets(lot)}[woo.pk] == "Sent"


def test_shadow_channel_sends_nothing(stock):
    lot = stock["part"]
    woo = Channel.objects.create(name="behobby.com", kind=Channel.Kind.WOOCOMMERCE, mode=Channel.Mode.SHADOW)
    Listing.objects.create(lot=lot, channel=woo, external_id="10:11")
    photos.make_main(photos.add(lot, _png()))
    lot.photo_channels = [woo.pk]
    lot.save()
    fake = FakeWoo()
    assert channel_photos.push_pending(woo, fake)["sent"] == 0 and fake.sent == []


def test_cost_change_without_reason_changes_nothing_and_points_at_the_field(stock, staff):
    """Yves: a missing reason must not lose what was typed; the warning goes next to the field."""
    lot = stock["part"]
    batch = lot.batches.first()
    r = staff.post(reverse("inventory:lot", args=[lot.pk]), {
        "action": "batches", "tab": "stock", f"c{batch.pk}": "0.05", f"b{batch.pk}": "90", "reason": ""}, follow=True)
    batch.refresh_from_db()
    assert batch.unit_cost != 0.05 and batch.quantity_remaining == 100  # nothing half-done
    html = r.content.decode()
    assert 'class="warning" data-field="reason"' in html and "needs a reason" in html
