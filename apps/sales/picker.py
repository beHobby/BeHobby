"""The picking screens: choose orders, walk the shelves once for all of them, then pack and ship.

Only paid orders ("to pick") with something left to pick can be picked; an order picked only
partly stays in that list, marked incomplete. Each order in a pick gets a letter and a colour
(A red, B blue...) so its items are easy to tell apart on the screen and in the trays.
"""

from dataclasses import dataclass, field
from string import ascii_uppercase

from django.db import transaction
from django.db.models import Prefetch

from apps.inventory.models import Lot

from .models import OrderLine, PickerSettings, PickSession, SalesOrder
from .picking import _describe, bins_for

COLORS = ["#c8344a", "#2f6fd1", "#2e9c5a", "#d98a00", "#8a4fd1", "#0f9aa8", "#d1477e", "#6b7a1f"]


def letter_for(index: int, labels: str = PickerSettings.Labels.LETTERS) -> str:
    if labels == PickerSettings.Labels.NUMBERS:
        return str(index + 1)
    return ascii_uppercase[index % 26] + ("" if index < 26 else str(index // 26))


def settings_for(user) -> PickerSettings:
    """The user's picker settings (defaults when they never changed them)."""
    if user is None or not user.is_authenticated:
        return PickerSettings()
    return PickerSettings.objects.filter(user=user).first() or PickerSettings(user=user)


def _orders(qs):
    return qs.select_related("channel", "customer", "shipping_address__country").prefetch_related(
        Prefetch("lines", queryset=OrderLine.objects.select_related("lot__item", "lot__color").order_by("id")))


@dataclass
class OrderCard:
    order: SalesOrder
    lots: int
    units: int
    picked: int
    value: object

    @property
    def to_pick(self):
        return self.units - self.picked

    short: bool = False

    @property
    def incomplete(self):
        """Partly picked, or a lot was found short at an earlier pick."""
        return self.to_pick > 0 and (self.picked > 0 or self.short)


def _card(order) -> OrderCard:
    lines = [l for l in order.lines.all() if l.lot_id]
    return OrderCard(order=order, lots=len(lines), units=sum(l.quantity for l in lines),
                     picked=sum(min(l.picked_quantity, l.quantity) for l in lines),
                     value=sum((l.line_total for l in order.lines.all()), 0),
                     short=any(l.short_picked for l in lines))


def order_groups() -> dict[str, list[OrderCard]]:
    """Open orders by stage: waiting for payment, to pick (paid), picked (to pack), packed (to ship)."""
    groups = {"waiting": [], "to_pick": [], "to_pack": [], "packed": []}
    S = SalesOrder.Status
    for order in _orders(SalesOrder.objects.filter(
            status__in=[S.AWAITING_PAYMENT, S.TO_PICK, S.PACKED], archived_at=None).order_by("ordered_at")):
        card = _card(order)
        if order.status == S.AWAITING_PAYMENT:
            groups["waiting"].append(card)
        elif order.status == S.PACKED:
            groups["packed"].append(card)
        elif card.to_pick > 0:
            groups["to_pick"].append(card)
        else:
            groups["to_pack"].append(card)
    return groups


def pickable(order_ids) -> list[SalesOrder]:
    orders = _orders(SalesOrder.objects.filter(pk__in=order_ids, status=SalesOrder.Status.TO_PICK))
    return [o for o in orders if _card(o).to_pick > 0]


def start(order_ids, user=None) -> PickSession | None:
    orders = pickable(order_ids)
    if not orders:
        return None
    session = PickSession.objects.create(user=user if user and user.is_authenticated else None)
    session.orders.set(orders)
    return session


def session_orders(session, labels=PickerSettings.Labels.LETTERS) -> list[tuple[SalesOrder, str, str]]:
    """[(order, label, colour)] in order number order."""
    orders = _orders(session.orders.all().order_by("number"))
    return [(o, letter_for(i, labels), COLORS[i % len(COLORS)]) for i, o in enumerate(orders)]


@dataclass
class Row:
    line: OrderLine
    order: SalesOrder
    letter: str
    color: str


@dataclass
class Step:
    lot: Lot
    bins: str
    sort_key: tuple
    image: str
    item: str
    name: str
    color: str
    condition: str
    rows: list = field(default_factory=list)

    @property
    def needed(self):
        return sum(r.line.quantity for r in self.rows)

    @property
    def picked(self):
        return sum(min(r.line.picked_quantity, r.line.quantity) for r in self.rows)

    @property
    def done(self):
        return self.picked >= self.needed

    @property
    def short(self):
        return not self.done and any(r.line.short_picked for r in self.rows)


def steps(session, labels=PickerSettings.Labels.LETTERS) -> list[Step]:
    """One step per lot, in bin order, holding the lines of every order in the pick."""
    ordered = session_orders(session, labels)
    lines = [(l, o, letter, colour) for o, letter, colour in ordered for l in o.lines.all() if l.lot_id]
    bins = bins_for({l.lot_id for l, *_ in lines})
    by_lot: dict[int, Step] = {}
    for line, order, letter, colour in lines:
        if line.lot_id not in by_lot:
            by_lot[line.lot_id] = Step(lot=line.lot, **_describe(line, bins))
        by_lot[line.lot_id].rows.append(Row(line, order, letter, colour))
    return sorted(by_lot.values(), key=lambda s: (s.sort_key, s.item))


def current(session, all_steps=None) -> Step | None:
    """The first step with something left to pick that wasn't skipped."""
    for step in all_steps if all_steps is not None else steps(session):
        if not step.done and step.lot.pk not in session.skipped_lots:
            return step
    return None


@transaction.atomic
def confirm(session, step: Step, quantities: dict[int, int]):
    """Record what was picked for each order line of a step (adds to what was picked before)."""
    for row in step.rows:
        line = row.line
        if not line.to_pick:
            continue
        try:
            qty = int(quantities.get(line.pk) or 0)
        except (TypeError, ValueError):
            qty = 0
        qty = min(max(qty, 0), line.to_pick)  # never more than ordered
        line.picked_quantity += qty
        line.short_picked = line.picked_quantity < line.quantity
        line.save(update_fields=["picked_quantity", "short_picked"])
    if not step.done and step.lot.pk not in session.skipped_lots:
        session.skipped_lots.append(step.lot.pk)  # short: move on, the order stays incomplete
        session.save(update_fields=["skipped_lots"])


def skip(session, step: Step):
    for row in step.rows:
        if row.line.to_pick and not row.line.short_picked:
            row.line.short_picked = True
            row.line.save(update_fields=["short_picked"])
    if step.lot.pk not in session.skipped_lots:
        session.skipped_lots.append(step.lot.pk)
        session.save(update_fields=["skipped_lots"])


def finish(session):
    from django.utils import timezone

    session.finished_at = timezone.now()
    session.save(update_fields=["finished_at"])


def unpick(order: SalesOrder):
    """Put an order back to nothing picked (e.g. picked into the wrong tray)."""
    order.lines.update(picked_quantity=0, short_picked=False)


# --- Options while picking a lot -------------------------------------------------------------------------

OPEN = [SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED]


def in_trays(lot) -> int:
    """Units of this lot already picked for open orders but still counted in stock (not shipped yet)."""
    return sum(OrderLine.objects.filter(lot=lot, order__status__in=OPEN, costs__isnull=True)
               .values_list("picked_quantity", flat=True))


def in_bin(lot) -> int:
    """What should physically be on the shelf now."""
    return max(lot.quantity - in_trays(lot), 0)


def set_quantity(lot, value: int, mode: str, user=None, reason="") -> int:
    """Change a lot's stock from the picker.

    mode "total": the lot's full quantity (as Bricqer shows it, with units of open orders still in it).
    mode "left": what is left on the shelf after picking; units already in trays are added back.
    """
    from apps.inventory.services import set_lot_quantity

    total = value + in_trays(lot) if mode == "left" else value
    return set_lot_quantity(lot, total, reference=f"picker:{mode}", user=user,
                            reason=reason or ("Left in bin after picking" if mode == "left" else "Total corrected"))


def bin_contents(location) -> list[tuple]:
    """[(lot, expected on the shelf)] for a bin audit, sorted by item."""
    from apps.inventory.models import Lot

    lots = (Lot.objects.filter(locations=location).select_related("item", "color")
            .order_by("item__number", "color__name", "condition"))
    return [(lot, in_bin(lot)) for lot in lots]


@transaction.atomic
def audit_bin(location, counts: dict[int, int], user=None) -> list[tuple]:
    """Apply counted quantities (lot id -> units on the shelf). Returns [(lot, change)] for lots that changed."""
    changed = []
    for lot, expected in bin_contents(location):
        if lot.pk in counts and counts[lot.pk] != expected:
            changed.append((lot, set_quantity(lot, counts[lot.pk], "left", user=user,
                                              reason=f"Bin audit {location.code}")))
    return changed


def lot_log(lot, limit=25):
    """Recent stock movements and the open orders holding this lot."""
    from apps.inventory.models import StockMovement

    moves = list(StockMovement.objects.filter(lot=lot).select_related("user").order_by("-at", "-id")[:limit])
    holding = (OrderLine.objects.filter(lot=lot, order__status__in=OPEN).select_related("order__channel")
               .order_by("order__number"))
    return moves, list(holding)


def links(lot) -> list[tuple[str, str]]:
    """[(label, url)] to look the item up on the marketplaces (and our own listing where known)."""
    from urllib.parse import quote

    from apps.channels.models import Channel, Listing

    item = lot.item
    bl = f"https://www.bricklink.com/v2/catalog/catalogitem.page?{item.item_type}={quote(item.number)}"
    if lot.color_id and item.item_type == "P":
        bl += f"#T=S&C={lot.color_id}"
    out = [("BrickLink", bl), ("BrickOwl", f"https://www.brickowl.com/search/catalog?query={quote(item.number)}")]
    for listing in Listing.objects.filter(lot=lot, channel__kind=Channel.Kind.BRICKLINK).exclude(external_id=""):
        out.append(("Our BrickLink lot", f"https://www.bricklink.com/inventory_detail.asp?invID={listing.external_id}"))
    return out

