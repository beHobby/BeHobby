"""Restore from an inventory backup: put lots back the way they were when the backup was made.

The shop picks what to put back:
- prices      price, sale %, minimum price, price lock;
- details     bulk, comments, remarks, listed/stockroom, status (active/archived);
- locations   the lot's bins;
- quantities  what was left of each batch (so the FIFO cost stays right). Off by default: anything sold since
              the backup comes back in stock.

Only lots and batches that still exist are touched. Lots and batches created after the backup are left as they
are (and counted, so the shop knows). Purchases, orders, costs and history are never changed. Every change is
logged like a hand edit (price history, stock movements), the marketplaces are queued for the lots BeSync
manages, and a backup of the current inventory is made first, so a restore can itself be undone.
"""

import json
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction

from . import backup, services
from .models import Lot, LotLocation, LotPriceHistory, StockBatch

PARTS = [
    ("prices", "Prices", "Price, sale %, minimum price and price lock."),
    ("details", "Lot details", "Bulk, comments, remarks, listed or stockroom, active or archived."),
    ("locations", "Locations", "The bins of each lot."),
    ("quantities", "Quantities", "What was left of each batch. Anything sold since the backup comes back in stock."),
]
DEFAULT_PARTS = ["prices", "details", "locations"]
PRICE_FIELDS = ["price", "sale_percent", "min_price", "price_locked"]
DETAIL_FIELDS = ["bulk", "comments", "remarks", "is_listed", "status"]
DECIMALS = {"price", "sale_percent", "min_price"}
LISTING = {"price", "sale_percent", "bulk", "comments", "is_listed", "status"}  # what the marketplaces see
LABELS = {"price": "Price", "sale_percent": "Sale %", "min_price": "Min price", "price_locked": "Price lock",
          "bulk": "Bulk", "comments": "Comment", "remarks": "Remarks", "is_listed": "Listed", "status": "Status",
          "locations": "Locations", "quantity": "Qty"}


class RestoreError(Exception):
    pass


@dataclass
class Snapshot:
    """What a backup says about each lot."""

    lots: dict = field(default_factory=dict)  # lot id -> fields
    locations: dict = field(default_factory=dict)  # lot id -> [codes], primary first
    batches: dict = field(default_factory=dict)  # batch id -> (lot id, quantity_remaining)


def read(path) -> Snapshot:
    try:
        with zipfile.ZipFile(path) as z:
            rows = json.loads(z.read("data.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        raise RestoreError(f"This is not a BeSync inventory backup ({e}).") from e
    snap, codes, links = Snapshot(), {}, []
    for row in rows:
        model, pk, f = row.get("model"), row.get("pk"), row.get("fields", {})
        if model == "inventory.lot":
            snap.lots[pk] = f
        elif model == "inventory.location":
            codes[pk] = f.get("code", "")
        elif model == "inventory.lotlocation":
            links.append(f)
        elif model == "inventory.stockbatch":
            snap.batches[pk] = (f["lot"], f["quantity_remaining"])
    for link in sorted(links, key=lambda f: not f.get("is_primary")):
        snap.locations.setdefault(link["lot"], []).append(codes.get(link["location"], ""))
    return snap


def _value(name, raw):
    if raw is None:
        return None
    return Decimal(str(raw)) if name in DECIMALS else raw


def _show(name, value):
    if value is None or value == "":
        return "–"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return " ".join(value) or "–"
    return str(value)


@dataclass
class Change:
    lot: Lot
    fields: dict  # name -> (now, then)
    batches: list = field(default_factory=list)  # (batch, now, then)


@dataclass
class Plan:
    changes: list
    counts: dict  # field label -> lots
    missing: int  # lots in the backup that no longer exist
    newer_lots: int  # lots made after the backup (left alone)
    newer_batches: int  # batches made after the backup (left alone)
    units: int  # net quantity change

    @property
    def lots(self):
        return len(self.changes)

    def sample(self, n=25):
        out = []
        for c in self.changes[:n]:
            out.append((c.lot, [f"{LABELS[k]}: {_show(k, a)} → {_show(k, b)}" for k, (a, b) in c.fields.items()]))
        return out


def plan(path, parts) -> Plan:
    """What a restore of these parts would change, without changing anything."""
    snap = read(path)
    names = (PRICE_FIELDS if "prices" in parts else []) + (DETAIL_FIELDS if "details" in parts else [])
    lots = Lot.objects.select_related("item", "color").in_bulk(list(snap.lots))
    now_codes = {}
    if "locations" in parts:
        for lot_id, code in (LotLocation.objects.filter(lot__in=list(lots)).order_by("-is_primary", "location__code")
                             .values_list("lot_id", "location__code")):
            now_codes.setdefault(lot_id, []).append(code)
    batch_now = {}
    if "quantities" in parts:
        batch_now = StockBatch.objects.in_bulk([b for b, (lot_id, _) in snap.batches.items() if lot_id in lots])
    by_lot = {}
    for batch_id, batch in batch_now.items():
        then = snap.batches[batch_id][1]
        if batch.quantity_remaining != then:
            by_lot.setdefault(batch.lot_id, []).append((batch, batch.quantity_remaining, then))
    changes, counts = [], {}
    for lot_id, lot in lots.items():
        f = snap.lots[lot_id]
        diff = {}
        for name in names:
            if name in f:
                then = _value(name, f[name])
                if getattr(lot, name) != then:
                    diff[name] = (getattr(lot, name), then)
        if "locations" in parts:
            then = [c for c in snap.locations.get(lot_id, []) if c]
            if now_codes.get(lot_id, []) != then:
                diff["locations"] = (now_codes.get(lot_id, []), then)
        batches = by_lot.get(lot_id, [])
        if batches:
            diff["quantity"] = (sum(b[1] for b in batches), sum(b[2] for b in batches))
        if diff:
            changes.append(Change(lot=lot, fields=diff, batches=batches))
            for name in diff:
                counts[LABELS[name]] = counts.get(LABELS[name], 0) + 1
    changes.sort(key=lambda c: c.lot.pk)
    newer_batches = 0
    if "quantities" in parts:
        newer_batches = StockBatch.objects.filter(lot__in=list(lots)).exclude(pk__in=list(snap.batches)).count()
    return Plan(changes=changes, counts=counts, missing=len(snap.lots) - len(lots),
                newer_lots=Lot.objects.exclude(pk__in=list(snap.lots)).count(), newer_batches=newer_batches,
                units=sum(b[2] - b[1] for c in changes for b in c.batches))


def run(name: str, parts, user=None) -> tuple[Plan, str]:
    """Restore these parts from the backup `name`. Makes a backup of the current inventory first.
    Returns the plan that was carried out and the name of that safety backup."""
    from apps.channels.outbox import queue_lot

    path = backup.path_for(name)
    if path is None:
        raise RestoreError("No such backup.")
    made = backup.backups_by_name().get(name)
    when = made.made.strftime("%d/%m/%Y %H:%M") if made else name
    safety = backup.make(note=f"Before restoring the backup of {when}", user=getattr(user, "username", "") or "")
    reason = f"Restored from backup of {when}"
    with transaction.atomic():
        p = plan(path, parts)
        for c in p.changes:
            lot = Lot.objects.select_for_update().get(pk=c.lot.pk)
            simple = [k for k in c.fields if k not in ("locations", "quantity")]
            if "price" in simple:
                LotPriceHistory.objects.create(lot=lot, old_price=lot.price, new_price=c.fields["price"][1],
                                               source="restore", user=user)
            for k in simple:
                setattr(lot, k, c.fields[k][1])
            if simple:
                lot.save(update_fields=simple + ["updated_at"])
            if "locations" in c.fields:
                services.set_locations(lot, c.fields["locations"][1], user=user)
            for batch, _, then in c.batches:
                services.set_batch_quantity(batch, then, user=user, reason=reason)
            if c.batches or LISTING & set(simple):
                queue_lot(lot)
    return p, safety.name
