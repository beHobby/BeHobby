"""Phone as camera for Photo search: pair a phone with the computer, photos taken on the phone show their
matches on the computer (and on the phone)."""

import base64
import io
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import PhoneLink

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I: easy to type on a phone
KEEP = 6  # results the computer can still fetch


def _expiry():
    return timezone.now() - timedelta(hours=PhoneLink.HOURS)


def link_for(user) -> PhoneLink:
    """The user's link that is still valid, or a new one."""
    link = PhoneLink.objects.filter(user=user, created_at__gte=_expiry()).first()
    if link:
        return link
    PhoneLink.objects.filter(created_at__lt=_expiry()).delete()
    while True:
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
        if not PhoneLink.objects.filter(code=code).exists():
            return PhoneLink.objects.create(user=user, token=secrets.token_urlsafe(18), code=code)


def live(token="", code="") -> PhoneLink | None:
    qs = PhoneLink.objects.filter(created_at__gte=_expiry())
    if token:
        return qs.filter(token=token).first()
    code = (code or "").strip().upper().replace(" ", "")
    return qs.filter(code=code).first() if code else None


def thumbnail(image) -> str:
    """A small JPEG of the photo as a data: URL, for the computer to show (or "" when it can't be read)."""
    try:
        from PIL import Image, ImageOps

        image.seek(0)
        im = ImageOps.exif_transpose(Image.open(image)).convert("RGB")
        im.thumbnail((480, 480))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=75)
        return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return ""
    finally:
        image.seek(0)


@transaction.atomic
def add_result(link: PhoneLink, photo: str, result: dict) -> int:
    link = PhoneLink.objects.select_for_update().get(pk=link.pk)
    link.photos += 1
    link.phone_seen_at = timezone.now()
    link.results = (link.results + [{"seq": link.photos, "at": timezone.now().isoformat(), "photo": photo,
                                     **result}])[-KEEP:]
    link.save(update_fields=["photos", "phone_seen_at", "results"])
    return link.photos


def qr_svg(url: str) -> str:
    """The link as a QR code (SVG), when the segno package is installed; else "" (the page shows the code)."""
    try:
        import segno
    except ImportError:
        return ""
    # omitsize: a viewBox instead of a fixed width/height, so the page can scale the code without cropping it.
    return segno.make(url, error="m").svg_inline(omitsize=True, dark="#1A1A22", light="#ffffff", border=4)
