"""The lot page History tab: every change in one list, newest first, with who did it (Yves, 6 Dec), filtered by
type and date range. Changes made by BeSync itself (orders, imports, repricing) show as "automatic"; changes made
by hand before 6 Dec 2026, when BeSync did not yet note who, show as "by hand"."""

from dataclasses import dataclass
from datetime import date, datetime, time

from django.utils import timezone

from .models import CostAdjustment, Lot, LotChange, LotPriceHistory, StockMovement

TYPES = [
    ("purchase", "Purchases"),
    ("sale", "Sales"),
    ("quantity", "Quantity corrections"),
    ("location", "Locations"),
    ("partout", "Part-outs"),
    ("cost", "Costs"),
    ("price", "Prices"),
    ("details", "Details"),
]
MOVEMENT_TYPE = {
    StockMovement.Kind.RECEIPT: "purchase", StockMovement.Kind.IMPORT: "purchase",
    StockMovement.Kind.SALE: "sale", StockMovement.Kind.CANCEL: "sale",
    StockMovement.Kind.STOCKTAKE: "quantity", StockMovement.Kind.CORRECTION: "quantity",
    StockMovement.Kind.SHORT_PICK: "quantity", StockMovement.Kind.MOVE: "location",
    StockMovement.Kind.PART_OUT: "partout",
}
FIELD_NAMES = {
    "comments": "Comment", "remarks": "Private note", "is_listed": "Listed for sale", "price_locked": "Price locked",
    "min_price": "Min price", "bulk": "Bulk qty", "reorder_point": "Low stock at", "sale_percent": "Sale %",
    "completeness": "Completeness", "ean": "EAN", "picture": "Picture",
}
LIMIT = 300


@dataclass
class Event:
    at: datetime
    type: str
    what: str
    change: str = ""
    tone: str = ""  # pos / neg
    note: str = ""
    user: str = ""
    by_hand: bool = False  # made by a person before BeSync noted who (older changes)
    from_location: str = ""
    to_location: str = ""

    @property
    def type_label(self):
        return dict(TYPES)[self.type]


def _day(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def filters(get) -> dict:
    kinds = [t for t in get.getlist("h") if t in dict(TYPES)]
    start, end = _day(get.get("from", "")), _day(get.get("to", ""))
    if start and end and start > end:
        start, end = end, start
    return {"types": kinds, "from": start, "to": end, "active": bool(kinds or start or end)}


def _who(user) -> str:
    return user.get_username() if user else ""


def events(lot: Lot, f: dict) -> tuple[list[Event], bool]:
    """(events newest first, cut off at LIMIT?)."""
    want = set(f["types"]) or set(dict(TYPES))
    tz = timezone.get_current_timezone()
    span = {}
    if f["from"]:
        span["at__gte"] = datetime.combine(f["from"], time.min, tz)
    if f["to"]:
        span["at__lte"] = datetime.combine(f["to"], time.max, tz)
    out: list[Event] = []

    kinds = [k for k, t in MOVEMENT_TYPE.items() if t in want]
    if kinds:
        for m in (lot.movements.filter(kind__in=kinds, **span).select_related("from_location", "to_location", "user")
                  .order_by("-at", "-id")[:LIMIT]):
            out.append(Event(
                at=m.at, type=MOVEMENT_TYPE[m.kind], what=m.get_kind_display(),
                change=f"{m.quantity:+d}" if m.quantity else "", tone="neg" if m.quantity < 0 else "pos" if m.quantity else "",
                note=" · ".join(x for x in (m.reference, m.reason) if x), user=_who(m.user),
                by_hand=m.kind in (StockMovement.Kind.MOVE, StockMovement.Kind.STOCKTAKE, StockMovement.Kind.CORRECTION),
                from_location=m.from_location.code if m.from_location else "",
                to_location=m.to_location.code if m.to_location else ""))
    if "cost" in want:
        for c in (CostAdjustment.objects.filter(batch__lot=lot, **span).select_related("user")
                  .order_by("-at")[:LIMIT]):
            was = f"was €{c.old_unit_cost:.4f}" if c.old_unit_cost is not None else "was no cost"
            out.append(Event(at=c.at, type="cost", what=f"Cost, batch {c.batch_id}", change=f"€{c.new_unit_cost:.4f}",
                             note=f"{was} · {c.reason}", user=_who(c.user), by_hand=True))
    if "price" in want:
        for p in lot.price_history.filter(**span).select_related("user")[:LIMIT]:
            was = f"was €{p.old_price:.2f}" if p.old_price is not None else ""
            out.append(Event(at=p.at, type="price", what="Price (incl. VAT)", change=f"€{p.new_price:.2f}",
                             note=" · ".join(x for x in (was, p.source) if x), user=_who(p.user),
                             by_hand=p.source in ("manual", "restore")))
    if "details" in want:
        for c in lot.changes.filter(**span).select_related("user")[:LIMIT]:
            out.append(Event(at=c.at, type="details", what=FIELD_NAMES.get(c.field, c.field.replace("_", " ")),
                             change=c.new, note=f"was {c.old}", user=_who(c.user), by_hand=True))
    out.sort(key=lambda e: e.at, reverse=True)
    return out[:LIMIT], len(out) > LIMIT


def log(lot: Lot, field: str, old, new, user=None) -> None:
    """A by-hand change the lot page makes outside update_lot (EAN, pictures)."""
    LotChange.objects.create(lot=lot, field=field, old=str(old or "–")[:500], new=str(new or "–")[:500], user=user)

