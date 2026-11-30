"""Pick lists and packing lists for orders.

A pick list walks the shelves once for several orders: every line of every chosen order,
grouped per lot and sorted by bin (Location.sort_order, then code). A packing list is one
A4 page per order with the address and a tick box per line.
"""

from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import ItemType
from apps.inventory.models import LotLocation

from .models import SalesOrder, Shipment

IMAGE_TYPE = {ItemType.PART: "PN", ItemType.SET: "SN", ItemType.MINIFIG: "MN", ItemType.GEAR: "GN",
              ItemType.BOOK: "BN", ItemType.INSTRUCTION: "IN", ItemType.ORIGINAL_BOX: "ON", ItemType.CATALOG: "CN"}
NO_BIN = "zzz"  # sorts lines without a bin last


def image_url(item, color_id) -> str:
    """BrickLink's picture of an item (in that colour for parts)."""
    kind = IMAGE_TYPE.get(item.item_type)
    if not kind:
        return ""
    color = color_id if item.item_type == ItemType.PART else 0
    return f"https://img.bricklink.com/ItemImage/{kind}/{color}/{item.number}.png"


def bins_for(lot_ids) -> dict[int, list]:
    """lot id -> its locations, primary first."""
    out = {}
    for ll in (LotLocation.objects.filter(lot_id__in=lot_ids).select_related("location")
               .order_by("-is_primary", "location__sort_order", "location__code")):
        out.setdefault(ll.lot_id, []).append(ll.location)
    return out


@dataclass
class Line:
    bins: str
    sort_key: tuple
    image: str
    item: str
    name: str
    color: str
    condition: str
    quantity: int
    orders: list = field(default_factory=list)  # [(order number, qty)]


def _describe(line, bins):
    lot = line.lot
    if lot is None:
        return dict(bins="?", sort_key=(10**9, NO_BIN), image="", item="", name=line.description,
                    color="", condition="")
    locs = bins.get(lot.pk, [])
    first = locs[0] if locs else None
    return dict(
        bins=", ".join(l.code for l in locs) or "-",
        sort_key=(first.sort_order, first.code) if first else (10**9, NO_BIN),
        image=image_url(lot.item, lot.color_id),
        item=f"{lot.item.number}", name=lot.item.name or line.description,
        color=lot.color.name if lot.color_id else "", condition={"N": "New", "U": "Used"}.get(lot.condition, ""),
    )


def _lines(orders):
    order_lines = [l for o in orders for l in o.lines.all()]
    return order_lines, bins_for({l.lot_id for l in order_lines if l.lot_id})


def pick_list(orders) -> list[Line]:
    order_lines, bins = _lines(orders)
    merged: dict = {}
    for ol in order_lines:
        key = ol.lot_id or f"x{ol.pk}"
        if key not in merged:
            merged[key] = Line(quantity=0, **_describe(ol, bins))
        merged[key].quantity += ol.quantity
        merged[key].orders.append((ol.order.number, ol.quantity))
    return sorted(merged.values(), key=lambda l: (l.sort_key, l.item))


def packing_lists(orders) -> list[tuple]:
    """[(order, [Line], total quantity)] with lines sorted by bin."""
    _, bins = _lines(orders)
    out = []
    for order in orders:
        lines = [Line(quantity=ol.quantity, **_describe(ol, bins)) for ol in order.lines.all()]
        out.append((order, sorted(lines, key=lambda l: (l.sort_key, l.item)), sum(l.quantity for l in lines)))
    return out


def orders_for(ids):
    return list(SalesOrder.objects.filter(pk__in=ids).select_related(
        "channel", "customer", "shipping_address__country", "pickup_point_address__country",
    ).prefetch_related("lines__lot__item", "lines__lot__color").order_by("number"))


@transaction.atomic
def mark_packed(orders) -> int:
    n = 0
    for order in orders:
        if order.status == SalesOrder.Status.TO_PICK:
            order.status = SalesOrder.Status.PACKED
            order.save(update_fields=["status", "updated_at"])
            n += 1
    return n


@transaction.atomic
def mark_shipped(orders, tracking_number: str = "", carrier: str = "") -> int:
    n = 0
    for order in orders:
        if order.status in (SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED):
            Shipment.objects.create(order=order, tracking_number=tracking_number, carrier=carrier,
                                    shipped_at=timezone.now())
            order.status = SalesOrder.Status.SHIPPED
            order.save(update_fields=["status", "updated_at"])
            n += 1
    return n
