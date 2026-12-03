"""Shadow mode: read what a platform shows, compare it with our stock, push nothing.

While Bricqer still manages the shops, this report shows where Bricqer's listings and our
database disagree, and it links each platform lot to our lot (Listing.external_id) so
the switch to live mode needs no manual matching.
"""

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.core.models import JobRun
from apps.inventory.models import Lot

from .adapters import ChannelAdapter
from .matching import LotMatcher
from .models import Channel, Listing
from .pricing import bricqer_tie_alternative, channel_price, channel_rule, rounding_tie_alternative

EXAMPLES = 20000  # differences kept per kind in the job summary (all, in practice)


@dataclass
class ShadowReport:
    channel: str
    remote_lots: int = 0
    matched: int = 0
    matched_by: Counter = field(default_factory=Counter)
    newly_linked: int = 0
    remote_units: int = 0
    empty_on_platform: int = 0
    our_units_listed: int = 0
    quantity_differences: list = field(default_factory=list)
    reserved_differences: list = field(default_factory=list)  # quantity differs by exactly the open orders
    price_differences: list = field(default_factory=list)
    only_on_platform: list = field(default_factory=list)
    only_in_our_stock: list = field(default_factory=list)
    unmapped_items: list = field(default_factory=list)
    ambiguous: list = field(default_factory=list)
    auto_fixed: int = 0  # lots queued to be put right (Settings › Inventory: fix sync errors automatically)

    def summary(self) -> dict:
        return {
            "channel": self.channel,
            "auto_fixed": self.auto_fixed,
            "remote_lots": self.remote_lots,
            "matched": self.matched,
            "matched_by": dict(self.matched_by),
            "newly_linked": self.newly_linked,
            "remote_units": self.remote_units,
            "empty_on_platform": self.empty_on_platform,
            "our_units_listed": self.our_units_listed,
            "counts": {
                "quantity_differences": len(self.quantity_differences),
                "reserved_differences": len(self.reserved_differences),
                "price_differences": len(self.price_differences),
                "only_on_platform": len(self.only_on_platform),
                "only_in_our_stock": len(self.only_in_our_stock),
                "unmapped_items": len(self.unmapped_items),
                "ambiguous": len(self.ambiguous),
            },
            "examples": {
                k: getattr(self, k)[:EXAMPLES]
                for k in ["quantity_differences", "reserved_differences", "price_differences", "only_on_platform", "only_in_our_stock",
                          "unmapped_items", "ambiguous"]
            },
        }

    def as_lines(self) -> list[str]:
        s = self.summary()
        lines = [
            f"Channel:                   {self.channel}",
            f"Lots on the platform:      {self.remote_lots:,} ({self.remote_units:,} units)",
            f"Empty lots on platform:    {self.empty_on_platform:,} (quantity 0, nothing matched them; ignored)",
            f"Our listed units:          {self.our_units_listed:,}",
            f"Matched to our lots:       {self.matched:,} "
            + ", ".join(f"{k} {v:,}" for k, v in sorted(self.matched_by.items())),
            f"Newly linked:              {self.newly_linked:,}",
        ]
        labels = {
            "quantity_differences": "Quantity differs:",
            "reserved_differences": "Open order not taken off:",
            "price_differences": "Price differs:",
            "only_on_platform": "Only on the platform:",
            "only_in_our_stock": "Only in our stock:",
            "unmapped_items": "Item not mapped yet:",
            "ambiguous": "Several lots fit:",
        }
        for key, label in labels.items():
            lines.append(f"{label:<27}{s['counts'][key]:,}")
        if self.auto_fixed:
            lines.append(f"{'Fixed automatically:':<27}{self.auto_fixed:,} (queued)")
        return lines


def _money(value) -> str:
    return f"{Decimal(value):.4f}"


def auto_fix(channel: Channel, report: ShadowReport) -> int:
    """Settings › Inventory, "fix sync errors automatically": queue the right quantity and price for every lot
    BeSync manages that differs on a live marketplace or is missing there. Lots Bricqer still manages, and
    marketplaces in shadow mode, are only reported."""
    from apps.inventory.models import InventorySettings

    from .outbox import queue_lot

    if channel.mode != Channel.Mode.LIVE or not InventorySettings.current().auto_fix_sync:
        return 0
    ids = {row["lot_id"] for key in ("quantity_differences", "price_differences", "only_in_our_stock")
           for row in getattr(report, key) if row.get("lot_id")}
    fixed = 0
    for lot in Lot.objects.filter(pk__in=ids, managed_by=Lot.ManagedBy.OWN):
        if queue_lot(lot, channels=[channel]):
            fixed += 1
    return fixed


def compare_inventory(channel: Channel, adapter: ChannelAdapter, *, price_tolerance=Decimal("0.0005")) -> ShadowReport:
    job = JobRun.objects.create(name=f"shadow_compare:{channel.name}")
    try:
        remote = adapter.fetch_inventory()
        report = _compare(channel, remote, price_tolerance)
        report.auto_fixed = auto_fix(channel, report)
    except BaseException as exc:  # also Ctrl+C or a closed SSH session, so no run stays "running" forever
        job.status, job.error, job.finished_at = JobRun.Status.FAILED, (str(exc) or type(exc).__name__)[:5000], timezone.now()
        job.save()
        raise
    job.status, job.summary, job.finished_at = JobRun.Status.OK, report.summary(), timezone.now()
    job.save()
    return report


def reserved_for_open_orders() -> dict[int, int]:
    """lot id -> units in open orders (not shipped, not cancelled) for lots Bricqer manages.

    In shadow mode BeSync records orders without touching stock, and Bricqer keeps the units in its
    batches (as "reserved for orders") until the order is shipped.
    """
    from apps.sales.models import OrderLine, SalesOrder

    open_statuses = [SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED]
    rows = (OrderLine.objects.filter(order__status__in=open_statuses, lot__managed_by=Lot.ManagedBy.BRICQER,
                                     costs__isnull=True)
            .values("lot_id").annotate(units=Sum("quantity")))
    return {r["lot_id"]: r["units"] for r in rows}


def _open_order_numbers() -> dict[int, list]:
    """lot id -> [[order pk, order number, channel], ...] of the open orders counted in reserved_for_open_orders."""
    from apps.sales.models import OrderLine, SalesOrder

    open_statuses = [SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED]
    out: dict[int, list] = {}
    for lot_id, pk, number, channel in (OrderLine.objects.filter(
            order__status__in=open_statuses, lot__managed_by=Lot.ManagedBy.BRICQER, costs__isnull=True)
            .values_list("lot_id", "order_id", "order__number", "order__channel__name").distinct()):
        out.setdefault(lot_id, []).append([pk, number, channel])
    return out


@transaction.atomic
def _compare(channel: Channel, remote, price_tolerance) -> ShadowReport:
    report = ShadowReport(channel=channel.name, remote_lots=len(remote))
    matcher = LotMatcher(channel)
    lots = {
        lot.id: lot
        for lot in Lot.objects.select_related("item").annotate(
            qty=Coalesce(Sum("batches__quantity_remaining"), 0)
        )
    }
    # Bricqer's export still counts units reserved for open orders; the platforms already took them off.
    reserved = reserved_for_open_orders()
    reserved_orders = _open_order_numbers()
    for lot_id, units in reserved.items():
        if lot_id in lots:
            lots[lot_id].qty = max(lots[lot_id].qty - units, 0)
    listings = {l.lot_id: l for l in Listing.objects.filter(channel=channel)}
    link_owner = {l.external_id: l.lot_id for l in listings.values() if l.external_id}
    seen_lots = set()
    now = timezone.now()
    rule = channel_rule(channel)

    def expected_qty(lot) -> int:
        return channel.shown_quantity(lot.qty) if lot.is_listed else 0

    def link(r, desc, lot_id, how):
        seen_lots.add(lot_id)
        lot = lots[lot_id]
        report.matched += 1
        report.matched_by[how] += 1

        # A remote lot belongs to one of our lots only: drop an older, wrong link to it.
        owner = link_owner.get(r.external_id)
        if owner is not None and owner != lot_id:
            listings[owner].external_id = ""
            listings[owner].save(update_fields=["external_id", "updated_at"])
        link_owner[r.external_id] = lot_id
        listing = listings.get(lot_id)
        if listing is None:
            listing = Listing.objects.create(lot=lot, channel=channel, external_id=r.external_id)
            listings[lot_id] = listing
            report.newly_linked += 1
        elif listing.external_id != r.external_id:
            listing.external_id = r.external_id
            report.newly_linked += 1
        # Remember what the platform shows now: a later live push compares against this.
        listing.pushed_quantity, listing.pushed_price, listing.pushed_at = r.quantity, r.price, now
        listing.save(update_fields=["external_id", "pushed_quantity", "pushed_price", "pushed_at", "updated_at"])

        expected = channel.shown_quantity(lot.qty) if lot.is_listed else 0
        if expected != r.quantity:
            row = {**desc, "lot_id": lot_id, "our_quantity": expected}
            if reserved.get(lot_id) and r.quantity == expected + reserved[lot_id]:
                # the marketplace still counts the units of an order that is open in BeSync
                report.reserved_differences.append({**row, "orders": reserved_orders.get(lot_id, [])})
            else:
                report.quantity_differences.append(row)
        expected_price = channel_price(lot.price, channel, rule)
        tie = rounding_tie_alternative(lot.price, channel, rule)
        if tie is None and lot.managed_by == Lot.ManagedBy.BRICQER:
            tie = bricqer_tie_alternative(expected_price)  # the price came from Bricqer + 10%, see from_bricqer
        if (channel.currency == "EUR" and abs(expected_price - r.price) > price_tolerance
                and not (tie is not None and abs(tie - r.price) <= price_tolerance)):
            report.price_differences.append({**desc, "lot_id": lot_id, "our_price": _money(expected_price),
                                             "base_price": _money(lot.price)})

    leftovers, unmapped = [], []
    # Platforms keep sold-out lots at quantity 0 next to a newer lot of the same item (BrickLink 4274 Blue:
    # 467856827 empty, 527180281 with 7). Match the lots with stock first, so they win our lot.
    # Likewise a platform can hold two live lots of one item (an older listing next to the one Bricqer
    # manages): the lot whose quantity is exactly ours is that one, even if we once linked the other.
    def exact_fit(r) -> bool:
        if r.item_type is None:
            return False
        fits = matcher.candidates(r.item_type, r.number, r.color_id, r.condition, r.completeness)
        return len(fits) == 1 and fits[0] in lots and expected_qty(lots[fits[0]]) == r.quantity

    for r in sorted(remote, key=lambda r: (r.quantity <= 0, not exact_fit(r))):
        report.remote_units += r.quantity
        desc = {"external_id": r.external_id, "item": f"{r.item_type or '?'}{r.number or r.remote_item_id}",
                "color_id": r.color_id, "condition": r.condition, "completeness": r.completeness,
                "remote_quantity": r.quantity,
                "remote_price": _money(r.price)}
        if r.item_type is None:
            # The platform doesn't say which BrickLink item this is (BrickOwl: no BrickLink number for
            # new sets and sticker sheets). A link made by an earlier pairing still holds.
            linked = matcher.by_external.get(r.external_id)
            if linked in lots and linked not in seen_lots:
                link(r, desc, linked, "external_id")
            else:
                unmapped.append((r, {**desc, "sku": r.sku}))
            continue
        lot_id, how = matcher.match(r.external_id, r.item_type, r.number, r.color_id, r.condition, r.completeness)
        if how == "ambiguous":
            # The same item in two of our lots (bought twice): Bricqer listed each lot separately,
            # so the platform lot with the same quantity is that lot, if only one has it.
            same_qty = [
                c for c in matcher.candidates(r.item_type, r.number, r.color_id, r.condition, r.completeness)
                if c not in seen_lots and c in lots
                and (channel.shown_quantity(lots[c].qty) if lots[c].is_listed else 0) == r.quantity
            ]
            if len(same_qty) == 1:
                lot_id, how = same_qty[0], "quantity"
        if how == "external_id" and lot_id in lots and expected_qty(lots[lot_id]) != r.quantity:
            # Twin lots (same item, colour and condition, bought twice): a link made earlier may point
            # at the twin. The one whose quantity is exactly the platform's is the right one.
            same_qty = [
                c for c in matcher.candidates(r.item_type, r.number, r.color_id, r.condition, r.completeness)
                if c != lot_id and c not in seen_lots and c in lots and expected_qty(lots[c]) == r.quantity
            ]
            if len(same_qty) == 1:
                lot_id, how = same_qty[0], "quantity"
        if lot_id is None or lot_id in seen_lots:
            if how == "ambiguous":
                report.ambiguous.append(desc)
            else:
                leftovers.append((r, desc))
            continue
        link(r, desc, lot_id, how)

    # Platform lots nothing matched by item: pair each with our one unmatched lot of the same type,
    # colour, condition, quantity and channel price. Catches items the platform files under another
    # number (BrickOwl lists 3660 as 76959, 2821 as 35700...). Only a single fit counts.
    if leftovers:
        free = {}
        for lot_id, lot in lots.items():
            if lot_id in seen_lots or not (lot.is_listed and lot.qty > 0 and lot.status == Lot.Status.ACTIVE):
                continue
            key = (lot.item.item_type, lot.color_id, lot.condition, channel.shown_quantity(lot.qty),
                   channel_price(lot.price, channel, rule))
            free.setdefault(key, []).append(lot_id)
        wanted = {}
        for r, desc in leftovers:
            wanted.setdefault((r.item_type, r.color_id, r.condition, r.quantity, r.price), []).append((r, desc))
        for key, group in wanted.items():
            fits = free.get(key, [])
            if key[3] > 0 and len(group) == 1 and len(fits) == 1:
                r, desc = group[0]
                link(r, desc, fits[0], "pairing")
            elif key[3] <= 0:
                report.empty_on_platform += len(group)
            else:
                report.only_on_platform.extend(desc for _, desc in group)

    # Platform lots of an unknown item: pair each with our one unmatched lot of the same condition,
    # quantity and channel price (BrickOwl 1191071, 1 at EUR 354.99, is our 10356-1 at 322.72 + 10%).
    if unmapped:
        free = {}
        for lot_id, lot in lots.items():
            if lot_id in seen_lots or not (lot.is_listed and lot.qty > 0 and lot.status == Lot.Status.ACTIVE):
                continue
            free.setdefault((lot.condition, expected_qty(lot), channel_price(lot.price, channel, rule)), []).append(lot_id)
        wanted = {}
        for r, desc in unmapped:
            wanted.setdefault((r.condition, r.quantity, r.price), []).append((r, desc))
        for key, group in wanted.items():
            fits = free.get(key, [])
            if key[1] > 0 and len(group) == 1 and len(fits) == 1:
                r, desc = group[0]
                link(r, desc, fits[0], "pairing")
            else:
                report.unmapped_items.extend(desc for _, desc in group)

    for lot_id, lot in lots.items():
        if lot.is_listed and lot.qty > 0 and lot.status == Lot.Status.ACTIVE:
            report.our_units_listed += lot.qty
            if lot_id not in seen_lots:
                report.only_in_our_stock.append({
                    "lot_id": lot_id, "item": f"{lot.item.item_type}{lot.item.number}", "color_id": lot.color_id,
                    "condition": lot.condition, "completeness": lot.completeness, "our_quantity": lot.qty,
                    "our_price": _money(lot.price),
                })
    return report
