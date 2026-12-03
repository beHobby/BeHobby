"""Themes and shop categories.

- BrickLink's category tree: the catalogue download has category names only, so the parents
  come from the API (GET /categories, one call).
- Brickset's theme for sets: BrickLink files a set under one category (10281-1 is in
  "Botanicals", not "Icons"), Brickset knows theme Icons / subtheme Botanical Collection.
The shop (WooCommerce) picks its own category from these with its own logic.
"""

import html
import json
from dataclasses import dataclass

from django.utils import timezone

from .models import CatalogItem, Category, ItemType

BRICKSET_URL = "https://brickset.com/api/v3.asmx/getSets"
BRICKSET_BATCH = 20  # set numbers per getSets call (a comma-separated setNumber)
BRICKSET_CALLS = 80  # Brickset allows about 100 getSets calls a day per key
THEMED_TYPES = (ItemType.SET,)


# -- BrickLink category tree ---------------------------------------------------------------

def refresh_bl_categories(adapter=None) -> int:
    """Store every BrickLink category with its parent. Returns how many rows changed."""
    if adapter is None:
        from apps.channels.adapters import adapter_for
        from apps.channels.models import Channel

        channel = Channel.objects.filter(kind=Channel.Kind.BRICKLINK).first()
        if channel is None:
            raise RuntimeError("No BrickLink channel")
        adapter = adapter_for(channel)
    rows = adapter._call("GET", "/categories", label="categories") or []
    known = {c.pk: c for c in Category.objects.all()}
    for r in rows:  # names first, so every parent exists
        cid, name = int(r["category_id"]), html.unescape(r.get("category_name") or "")[:200]  # BrickLink sends &#40; for (
        if cid not in known:
            known[cid] = Category.objects.create(id=cid, name=name)
        elif name and known[cid].name != name:
            known[cid].name = name
            known[cid].save(update_fields=["name"])
    changed = 0
    for r in rows:
        cat = known[int(r["category_id"])]
        parent = int(r.get("parent_id") or 0) or None
        if parent not in known or parent == cat.pk:
            parent = None
        if cat.parent_id != parent:
            cat.parent_id = parent
            cat.save(update_fields=["parent"])
            changed += 1
    return changed


# -- Brickset themes -----------------------------------------------------------------------

@dataclass
class ThemeResult:
    found: int = 0
    missing: int = 0
    calls: int = 0
    left: int = 0
    stopped: str = ""


def theme_queue():
    """Sets in stock (any lot) that Brickset was never asked about."""
    return (CatalogItem.objects.filter(item_type__in=THEMED_TYPES, lots__isnull=False, theme_checked_at__isnull=True)
            .distinct().order_by("number"))


def _brickset_key() -> str:
    from apps.channels.credentials import channel_secret

    return channel_secret("BRICKSET", "API_KEY")


def _get_sets(numbers: list[str], key: str, session) -> list[dict]:
    params = {"setNumber": ",".join(numbers), "pageSize": 500, "extendedData": 0}
    r = session.get(BRICKSET_URL, params={"apiKey": key, "userHash": "", "params": json.dumps(params)}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "success":
        raise RuntimeError(f"Brickset: {data.get('message') or data.get('status')}")
    return data.get("sets") or []


def refresh_brickset_themes(max_calls: int = BRICKSET_CALLS, session=None) -> ThemeResult:
    """Ask Brickset for the theme of sets in stock, BRICKSET_BATCH numbers per call."""
    import requests

    session = session or requests.Session()
    key = _brickset_key()
    todo = list(theme_queue())
    out = ThemeResult(left=len(todo))
    single = False  # Brickset ignored a list once: ask one by one
    while todo:
        if out.calls >= max_calls:
            out.stopped = "call limit"
            break
        batch = todo[:1 if single else BRICKSET_BATCH]
        sets = _get_sets([i.number for i in batch], key, session)
        out.calls += 1
        if not sets and len(batch) > 1:
            single = True
            continue
        by_number = {f"{s.get('number')}-{s.get('numberVariant') or 1}": s for s in sets}
        now = timezone.now()
        for item in batch:
            s = by_number.get(item.number)
            item.theme_checked_at = now
            if s:
                item.theme = (s.get("theme") or "")[:100]
                item.subtheme = (s.get("subtheme") or "")[:100]
                item.theme_group = (s.get("themeGroup") or "")[:100]
                out.found += 1
            else:
                out.missing += 1
            item.save(update_fields=["theme", "subtheme", "theme_group", "theme_checked_at", "updated_at"])
        todo = todo[len(batch):]
        out.left = len(todo)
    return out



def theme_label(item) -> str:
    """Icons › Botanical Collection, or ""."""
    return " › ".join(x for x in (item.theme, item.subtheme) if x)
