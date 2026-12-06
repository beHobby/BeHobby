"""Own pictures of a lot (Yves, 6 Dec): taken by the shop, never copied from another platform.

Uploaded on the lot page (from a computer or straight from a phone camera), turned upright, shrunk and kept as
JPEG. They are extra pictures: the catalogue picture stays the main one unless the shop picks one of its own as
main (Lot.main_photo). Only then does BeSync show it instead of the catalogue picture, and the marketplaces the
shop ticks get it where their API allows (see apps/channels/photos.py).
"""

import io
import secrets

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.urls import reverse
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import Lot, LotPhoto

MAX_SIDE = 1600
THUMB_SIDE = 400
MAX_UPLOAD = 15 * 1024 * 1024  # 15 MB: a phone photo
MAX_PER_LOT = 12
BRICKLINK_BOX = (800, 600)  # BrickLink's largest picture for an item for sale


class PhotoError(ValueError):
    pass


def _jpeg(img: Image.Image, side: int | None = None, box: tuple[int, int] | None = None) -> bytes:
    img = img.copy()
    if box:
        img.thumbnail(box, Image.LANCZOS)
    elif side:
        img.thumbnail((side, side), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88, optimize=True, progressive=True)
    return out.getvalue()


def _open(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise PhotoError("That file is not a picture BeSync can read (use JPG, PNG or WebP).") from None
    img = ImageOps.exif_transpose(img)  # phone photos: turn them the right way up
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        white = Image.new("RGB", img.size, "white")
        white.paste(img, mask=img.split()[-1])
        img = white
    return img.convert("RGB")


@transaction.atomic
def add(lot: Lot, upload, user=None) -> LotPhoto:
    if lot.photos.count() >= MAX_PER_LOT:
        raise PhotoError(f"A lot can have {MAX_PER_LOT} pictures at most.")
    if upload.size > MAX_UPLOAD:
        raise PhotoError(f"{upload.name} is too big (15 MB at most).")
    img = _open(upload.read())
    big = _jpeg(img, MAX_SIDE)
    w, h = Image.open(io.BytesIO(big)).size
    last = lot.photos.aggregate(m=Max("position"))["m"]
    return LotPhoto.objects.create(
        lot=lot, position=0 if last is None else last + 1, image=big, thumb=_jpeg(img, THUMB_SIDE),
        width=w, height=h, token=secrets.token_urlsafe(24), uploaded_by=user,
    )


def make_main(photo: LotPhoto | None, lot: Lot | None = None) -> None:
    """Use this own picture as the lot's main picture; None = back to the catalogue picture."""
    lot = photo.lot if photo else lot
    lot.main_photo = photo
    lot.save(update_fields=["main_photo", "updated_at"])


@transaction.atomic
def delete(photo: LotPhoto) -> None:
    lot = photo.lot
    photo.delete()
    for i, p in enumerate(lot.photos.all()):
        if p.position != i:
            p.position = i
            p.save(update_fields=["position"])


def for_bricklink(photo: LotPhoto) -> bytes:
    """The picture at BrickLink's size (800 x 600 at most), to upload there by hand."""
    return _jpeg(_open(bytes(photo.image)), box=BRICKLINK_BOX)


def main(lot: Lot) -> LotPhoto | None:
    """The own picture chosen as main, or None when the catalogue picture is the main one."""
    return lot.main_photo


def thumb_url(photo: LotPhoto) -> str:
    return reverse("inventory:photo", args=[photo.pk, "thumb"])


def public_url(photo: LotPhoto) -> str:
    """The link a marketplace downloads the picture from: no login, the long random token is the key."""
    return public_base() + reverse("inventory:photo_public", args=[photo.token])


def public_base() -> str:
    base = getattr(settings, "PUBLIC_URL", "")
    if base:
        return base.rstrip("/")
    hosts = [h for h in settings.ALLOWED_HOSTS if h not in ("localhost", "127.0.0.1", "*") and not h.startswith(".")]
    return f"https://{hosts[0]}" if hosts else "http://localhost:8000"


def main_thumbs(lot_ids) -> dict[int, str]:
    """{lot id: thumbnail url of the own picture chosen as main} for a page of lots, in one query.
    Lots without a chosen one are left out: they keep the catalogue picture."""
    return {lot_id: reverse("inventory:photo", args=[pk, "thumb"])
            for lot_id, pk in Lot.objects.filter(pk__in=list(lot_ids), main_photo__isnull=False)
            .values_list("pk", "main_photo_id")}
