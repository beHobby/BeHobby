"""Photo search with Brickognize (https://brickognize.com): send a picture, get the LEGO items it looks like.

The browser sends the photo to BeSync, BeSync forwards it to Brickognize and adds what we have in stock for each
match. Nothing is stored. Brickognize is free and needs no key; its answers use BrickLink item numbers.
"""

import re
from collections import defaultdict

import requests
from django.db.models import Count, Sum

from apps.catalog.models import Color, ItemType
from apps.core.version import USER_AGENT

API = "https://api.brickognize.com"
ENDPOINTS = {"": "/predict/", "P": "/predict/parts/", "M": "/predict/figs/", "S": "/predict/sets/"}
KINDS = [("", "Anything"), ("P", "Parts"), ("M", "Minifigs"), ("S", "Sets")]
TYPES = {"part": ItemType.PART, "fig": ItemType.MINIFIG, "set": ItemType.SET, "sticker": ItemType.PART}
MAX_BYTES = 8 * 1024 * 1024
TIMEOUT = 30
BL_LINK = re.compile(r"[?&]([SPMGBIO])=([^&#]+)")


class ScanError(Exception):
    """Something the shop should read: no photo, too big, Brickognize down."""


def predict(image, kind: str = "", session=requests) -> dict:
    """Ask Brickognize what `image` (an uploaded file) shows. Returns the raw answer."""
    if image is None:
        raise ScanError("Take or choose a photo first.")
    if image.size > MAX_BYTES:
        raise ScanError("That photo is too big (8 MB at most).")
    if not (getattr(image, "content_type", "") or "").startswith("image/"):
        raise ScanError("That file isn't a photo.")
    params = {"top_k_items": 8}
    if kind in ("", "P"):
        params["predict_color"] = "true"
    try:
        r = session.post(API + ENDPOINTS.get(kind, "/predict/"), params=params, timeout=TIMEOUT,
                         headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                         files={"query_image": (image.name or "photo.jpg", image.read(), image.content_type)})
    except requests.RequestException as exc:
        raise ScanError(f"Brickognize can't be reached right now ({exc.__class__.__name__}). Try again in a moment.")
    if r.status_code != 200:
        raise ScanError(f"Brickognize answered {r.status_code}. Try another photo or try again later.")
    try:
        return r.json()
    except ValueError:
        raise ScanError("Brickognize sent an answer BeSync can't read.") from None


def _bricklink_no(candidate) -> tuple[str, str]:
    """(our item type, BrickLink number) for one Brickognize match, from its BrickLink link when it has one."""
    item_type = TYPES.get(candidate.get("type"), ItemType.PART)
    for site in candidate.get("external_sites") or []:
        if (site.get("name") or "").lower() == "bricklink":
            m = BL_LINK.search(site.get("url") or "")
            if m:
                return m.group(1), requests.utils.unquote(m.group(2))
    return item_type, str(candidate.get("id") or "")


def _colors(answer) -> list[dict]:
    """Colour guesses (Brickognize sends them when asked), matched to our colours by BrickLink id or name."""
    raw = answer.get("colors") or []
    if not isinstance(raw, list):
        return []
    known = {c.pk: c for c in Color.objects.all()}
    by_name = {c.name.lower(): c for c in known.values()}
    out = []
    for c in raw[:5]:
        if not isinstance(c, dict):
            continue
        ours = None
        if str(c.get("id", "")).isdigit():
            ours = known.get(int(c["id"]))
        ours = ours or by_name.get(str(c.get("name", "")).lower())
        out.append({"name": ours.name if ours else str(c.get("name", "")), "id": ours.pk if ours else None,
                    "rgb": ours.rgb if ours else "", "score": round(float(c.get("score") or 0) * 100)})
    return out


def matches(answer) -> dict:
    """Brickognize's answer, each match with what we have of it in stock (lots and pieces, every colour)."""
    from .models import Lot

    found = []
    for c in (answer.get("items") or [])[:8]:
        item_type, number = _bricklink_no(c)
        found.append({"type": item_type, "number": number, "name": c.get("name") or "", "image": c.get("img_url") or "",
                      "score": round(float(c.get("score") or 0) * 100), "category": c.get("category") or "",
                      "bricklink": next((s.get("url") for s in c.get("external_sites") or []
                                         if (s.get("name") or "").lower() == "bricklink"), "")})
    numbers = defaultdict(set)
    for f in found:
        numbers[f["type"]].add(f["number"])
        if f["type"] == ItemType.SET and "-" not in f["number"]:
            numbers[f["type"]].add(f["number"] + "-1")
    stock = {}
    for t, nums in numbers.items():
        for row in (Lot.objects.exclude(status=Lot.Status.ARCHIVED)
                    .filter(item__item_type=t, item__number__in=nums, batches__quantity_remaining__gt=0)
                    .values("item__number").annotate(lots=Count("id", distinct=True),
                                                     units=Sum("batches__quantity_remaining"))):
            stock[(t, row["item__number"])] = row
    for f in found:
        row = stock.get((f["type"], f["number"])) or stock.get((f["type"], f["number"] + "-1"))
        if row and row["item__number"] != f["number"]:
            f["number"] = row["item__number"]
        f["lots"] = row["lots"] if row else 0
        f["units"] = row["units"] if row else 0
        f["sku"] = f"{f['type']}{f['number']}"
        f["label"] = f"{ItemType(f['type']).label} {f['number']}" if f["type"] in ItemType.values else f["sku"]
    return {"items": found, "colors": _colors(answer), "box": answer.get("bounding_box") or None}
