"""Inventory backups: a snapshot the shop makes by hand before something big (repricing, a mass update, a
large import), with a note saying why, and can restore from (restore.py). Kept until the shop deletes it. (The server's own nightly database
dump is separate and not shown here.)

What's in the zip:
- data.json    every lot, batch (with its cost), location, movement, price change and cost correction, the
               purchases and suppliers, in Django's own format (what a restore reads);
- lots.csv     the lots as a spreadsheet (Excel, ;), readable without BeSync;
- bricklink.xml the lots as BrickLink XML, to put the stock back on BrickLink if all else fails;
- manifest.json when, by whom, why (the note), which version, how many lots/pieces and the value.
"""

import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.core import serializers
from django.utils import timezone

from . import browse, export
from .models import (
    CostAdjustment,
    Location,
    Lot,
    LotLocation,
    LotPriceHistory,
    PricingFormula,
    StockBatch,
    StockMovement,
)

MAX_UPLOAD = 500 * 1024 * 1024
NAME = re.compile(r"^besync-inventory-(\d{4}-\d{2}-\d{2})-(\d{6})\.zip$")


def folder() -> Path:
    path = Path(getattr(settings, "BACKUP_DIR", settings.BASE_DIR / "backups"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _models():
    from apps.purchasing.models import Purchase, PurchaseLine, Supplier, SupplierAlias

    return [Location, Supplier, SupplierAlias, Purchase, PurchaseLine, Lot, LotLocation, StockBatch, StockMovement,
            LotPriceHistory, CostAdjustment, PricingFormula]


def make(note: str = "", user: str = "", now=None) -> Path:
    """Write one backup zip now; `note` says why (such as "Before repricing")."""
    from apps.core.health import running_commit

    now = timezone.localtime(now or timezone.now())
    path = folder() / f"besync-inventory-{now:%Y-%m-%d-%H%M%S}.zip"
    while path.exists():  # two in the same second: never overwrite one
        now += timedelta(seconds=1)
        path = folder() / f"besync-inventory-{now:%Y-%m-%d-%H%M%S}.zip"
    all_lots = browse.lots(browse.Filters(stock="all"))
    totals = browse.totals(browse.lots(browse.Filters()))
    manifest = {
        "made_at": now.isoformat(), "note": note.strip()[:200], "made_by": user, "version": running_commit().get("commit", ""),
        "lots": Lot.objects.count(), "lots_in_stock": totals.lots, "pieces": totals.units,
        "sell_value": str(round(totals.sell_value or 0, 2)), "cost_value": str(round(totals.cost_value or 0, 2)),
        "tables": {m.__name__: m.objects.count() for m in _models()},
    }
    tmp = path.with_suffix(".part")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
        with z.open("data.json", "w") as f:
            f.write(b"[")
            first = True
            for model in _models():
                for obj in model.objects.order_by("pk").iterator(chunk_size=2000):
                    if not first:
                        f.write(b",\n")
                    f.write(serializers.serialize("json", [obj])[1:-1].encode())
                    first = False
            f.write(b"]\n")
        z.writestr("lots.csv", export.table(all_lots, excel=True))
        z.writestr("bricklink.xml", export.bricklink_xml(browse.lots(browse.Filters())))
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
        z.writestr("README.txt", __doc__)
    tmp.rename(path)
    return path


@dataclass
class Backup:
    name: str
    path: Path
    made: datetime
    size: int
    manifest: dict


def backups() -> list[Backup]:
    """The backups on disk, newest first."""
    out = []
    for p in folder().glob("besync-inventory-*.zip"):
        m = NAME.match(p.name)
        if not m:
            continue
        try:
            with zipfile.ZipFile(p) as z:
                manifest = json.loads(z.read("manifest.json"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            manifest = {}
        made = timezone.make_aware(datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M%S"))  # noqa: DTZ007
        out.append(Backup(name=p.name, path=p, made=made, size=p.stat().st_size, manifest=manifest))
    return sorted(out, key=lambda b: b.made, reverse=True)


def path_for(name: str) -> Path | None:
    """The file of a backup by its name, never anything else on the disk."""
    if not NAME.match(name or ""):
        return None
    path = folder() / name
    return path if path.is_file() else None


def delete(name: str) -> bool:
    path = path_for(name)
    if path is None:
        return False
    path.unlink()
    return True


def backups_by_name() -> dict[str, Backup]:
    return {b.name: b for b in backups()}


def upload(fileobj) -> Path:
    """Put a backup the shop downloaded earlier back on the list (for example after moving server)."""
    data = fileobj.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise ValueError("This file is too big for a BeSync inventory backup.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            manifest = json.loads(z.read("manifest.json"))
            z.getinfo("data.json")
        made = timezone.localtime(datetime.fromisoformat(manifest["made_at"]))
    except (KeyError, ValueError, zipfile.BadZipFile) as e:
        raise ValueError("This is not a BeSync inventory backup.") from e
    path = folder() / f"besync-inventory-{made:%Y-%m-%d-%H%M%S}.zip"
    if not path.exists():
        path.write_bytes(data)
    return path
