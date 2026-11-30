"""Import BrickLink's catalogue download (bricklink.com/catalogDownload.asp, XML format).

Each file is <CATALOG><ITEM>...</ITEM>...</CATALOG>; what an ITEM holds tells the kind:
- items:      ITEMTYPE, ITEMID, ITEMNAME, CATEGORY, ITEMYEAR, ITEMWEIGHT, ITEMDIMX/Y/Z
- colours:    COLOR, COLORNAME, COLORRGB, COLORTYPE
- categories: CATEGORY, CATEGORYNAME
- codes:      ITEMTYPE, ITEMID, COLOR (a colour *name*), CODENAME (LEGO element id)

Files can be given one by one or in a zip; their names don't matter. Categories and
colours are read first, then items, then codes. Existing rows are updated, never deleted.
"""

import html
import io
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from defusedxml import ElementTree as ET
from django.db import transaction

from .models import CatalogExternalId, CatalogItem, Category, Color, ItemType

BATCH = 2000


class CatalogFileError(ValueError):
    pass


@dataclass
class CatalogImportReport:
    files: dict = field(default_factory=dict)  # name -> kind
    categories: int = 0
    colors: int = 0
    items_created: Counter = field(default_factory=Counter)
    items_updated: Counter = field(default_factory=Counter)
    items_seen: int = 0
    codes: int = 0
    codes_skipped: int = 0
    stocked_not_in_catalog: list = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [f"{name}: {kind}" for name, kind in self.files.items()]
        out.append(f"Categories: {self.categories:,}   Colours: {self.colors:,}")
        for t in sorted(set(self.items_created) | set(self.items_updated)):
            label = ItemType(t).label
            out.append(f"{label}: {self.items_created[t]:,} new, {self.items_updated[t]:,} updated")
        if self.items_seen and not (self.items_created or self.items_updated):
            out.append(f"Items: {self.items_seen:,} read, all already up to date")
        out.append(f"LEGO element codes: {self.codes:,} stored, {self.codes_skipped:,} skipped (unknown item or colour)")
        if self.stocked_not_in_catalog:
            out.append(f"In our stock but not in the BrickLink catalogue: {len(self.stocked_not_in_catalog)}")
            out += [f"  {x}" for x in self.stocked_not_in_catalog[:50]]
        return out


def _text(el, tag) -> str:
    return html.unescape((el.findtext(tag) or "").strip())


def _dec(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
    except (InvalidOperation, TypeError):
        return None
    return value if value > 0 else None


def _weight(text: str) -> Decimal | None:
    value = _dec(text)
    return value.quantize(Decimal("0.01")) if value is not None else None


def _int(text: str) -> int | None:
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def read_files(named: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """Unpack zips; keep XML files."""
    out = []
    for name, data in named:
        if data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    if not info.is_dir() and info.filename.lower().endswith((".xml", ".txt")):
                        out.append((info.filename, zf.read(info)))
        else:
            out.append((name, data))
    return out


def _parse(name: str, data: bytes) -> tuple[str, list]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        try:  # some downloads are Windows-1252 without saying so
            text = data.decode("cp1252", errors="replace")
            root = ET.fromstring(text.split("?>", 1)[1] if text.lstrip().startswith("<?xml") else text)
        except ET.ParseError:
            root = None
        if root is not None:
            return _kind(name, root)
        raise CatalogFileError(f"{name}: not a BrickLink XML download ({exc}). Choose 'XML' as format.") from None
    return _kind(name, root)


def _kind(name: str, root) -> tuple[str, list]:
    items = root.findall("ITEM")
    if not items:
        return "empty", []
    first = items[0]
    if first.find("CODENAME") is not None:
        return "codes", items
    if first.find("COLORNAME") is not None:
        return "colors", items
    if first.find("CATEGORYNAME") is not None:
        return "categories", items
    if first.find("ITEMID") is not None:
        return "items", items
    if first.find("ITEMTYPENAME") is not None:
        return "item types (not needed)", []
    raise CatalogFileError(f"{name}: unknown kind of BrickLink file")


@transaction.atomic
def import_catalog(named_files: list[tuple[str, bytes]]) -> CatalogImportReport:
    report = CatalogImportReport()
    parsed = {"categories": [], "colors": [], "items": [], "codes": []}
    for name, data in read_files(named_files):
        kind, items = _parse(name, data)
        report.files[name] = f"{kind} ({len(items):,})"
        if kind in parsed:
            parsed[kind].extend(items)

    for el in parsed["categories"]:
        cid = _int(_text(el, "CATEGORY"))
        if cid is not None:
            Category.objects.update_or_create(id=cid, defaults={"name": _text(el, "CATEGORYNAME")[:200]})
            report.categories += 1

    for el in parsed["colors"]:
        cid = _int(_text(el, "COLOR"))
        if cid is not None:
            Color.objects.update_or_create(id=cid, defaults={
                "name": _text(el, "COLORNAME")[:100], "rgb": _text(el, "COLORRGB")[:6],
                "color_type": _text(el, "COLORTYPE")[:30],
            })
            report.colors += 1

    report.items_seen = len(parsed["items"])
    if parsed["items"]:
        _import_items(parsed["items"], report)
    if parsed["codes"]:
        _import_codes(parsed["codes"], report)

    if parsed["items"]:
        # Stock whose item BrickLink doesn't know (typos such as 40777 for 40777-1)
        known = {(el.findtext("ITEMTYPE") or "").strip() + "|" + (el.findtext("ITEMID") or "").strip()
                 for el in parsed["items"]}
        types = {(el.findtext("ITEMTYPE") or "").strip() for el in parsed["items"]}
        for item in CatalogItem.objects.filter(lots__isnull=False, item_type__in=types).distinct():
            if f"{item.item_type}|{item.number}" not in known:
                report.stocked_not_in_catalog.append(f"{item.item_type}{item.number} {item.name}"[:120])
    return report


def _import_items(elements, report: CatalogImportReport):
    categories = set(Category.objects.values_list("id", flat=True))
    existing = {(i.item_type, i.number): i for i in CatalogItem.objects.all()}
    new, changed = [], []
    fields = ["name", "category_id", "year_released", "weight_g", "dimensions", "source"]
    for el in elements:
        item_type = _text(el, "ITEMTYPE").upper()
        number = _text(el, "ITEMID")
        if item_type not in ItemType.values or not number:
            continue
        cat = _int(_text(el, "CATEGORY"))
        dims = " x ".join(d for d in (_text(el, "ITEMDIMX"), _text(el, "ITEMDIMY"), _text(el, "ITEMDIMZ"))
                          if d and d not in ("0", "0.0"))
        values = {
            "name": _text(el, "ITEMNAME")[:300],
            "category_id": cat if cat in categories else None,
            "year_released": _int(_text(el, "ITEMYEAR")) or None,
            "weight_g": _weight(_text(el, "ITEMWEIGHT")),
            "dimensions": dims[:50],
            "source": CatalogItem.Source.BRICKLINK,
        }
        item = existing.get((item_type, number))
        if item is None:
            item = CatalogItem(item_type=item_type, number=number, **values)
            existing[(item_type, number)] = item
            new.append(item)
            report.items_created[item_type] += 1
        else:
            if values["category_id"] is None:
                values["category_id"] = item.category_id  # keep a category we had when BrickLink's isn't loaded
            if any(getattr(item, k) != v for k, v in values.items()):
                for k, v in values.items():
                    setattr(item, k, v)
                changed.append(item)
                report.items_updated[item_type] += 1
    CatalogItem.objects.bulk_create(new, batch_size=BATCH)
    CatalogItem.objects.bulk_update(changed, fields, batch_size=BATCH)


def _import_codes(elements, report: CatalogImportReport):
    items = {(t, n): pk for pk, t, n in CatalogItem.objects.values_list("pk", "item_type", "number")}
    colors = {}
    for pk, name in Color.objects.values_list("id", "name"):
        colors.setdefault(name.strip().lower(), pk)
    rows = []
    for el in elements:
        item_id = items.get((_text(el, "ITEMTYPE").upper(), _text(el, "ITEMID")))
        color_id = colors.get(_text(el, "COLOR").lower())
        code = _text(el, "CODENAME")
        if item_id is None or color_id is None or not code:
            report.codes_skipped += 1
            continue
        rows.append(CatalogExternalId(item_id=item_id, color_id=color_id, marketplace="lego", external_id=code[:60],
                                      source="bricklink_codes"))
    CatalogExternalId.objects.bulk_create(rows, batch_size=BATCH, ignore_conflicts=True)
    report.codes = len(rows)
