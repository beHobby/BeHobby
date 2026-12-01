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

from .models import OrderLine, PickSession, SalesOrder
from .picking import _describe, bins_for

COLORS = ["#c8344a", "#2f6fd1", "#2e9c5a", "#d98a00", "#8a4fd1", "#0f9aa8", "#d1477e", "#6b7a1f"]


def letter_for(index: int) -> str:
    return ascii_uppercase[index % 26] + ("" if index < 26 else str(index // 26))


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

    @property
    def incomplete(self):
        return 0 < self.picked < self.units


def _card(order) -> OrderCard:
    lines = [l for l in order.lines.all() if l.lot_id]
    return OrderCard(order=order, lots=len(lines), units=sum(l.quantity for l in lines),
                     picked=sum(min(l.picked_quantity, l.quantity) for l in lines),
                     value=sum((l.line_total for l in order.lines.all()), 0))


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


def session_orders(session) -> list[tuple[SalesOrder, str, str]]:
    """[(order, letter, colour)] in order number order."""
    orders = _orders(session.orders.all().order_by("number"))
    return [(o, letter_for(i), COLORS[i % len(COLORS)]) for i, o in enumerate(orders)]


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


def steps(session) -> list[Step]:
    """One step per lot, in bin order, holding the lines of every order in the pick."""
    ordered = session_orders(session)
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
        qty = max(int(quantities.get(row.line.pk, 0) or 0), 0)
        if qty:
            row.line.picked_quantity = min(row.line.picked_quantity + qty, row.line.quantity)
            row.line.save(update_fields=["picked_quantity"])
    if not step.done and step.lot.pk not in session.skipped_lots:
        session.skipped_lots.append(step.lot.pk)  # short: move on, the order stays incomplete
        session.save(update_fields=["skipped_lots"])


def skip(session, step: Step):
    if step.lot.pk not in session.skipped_lots:
        session.skipped_lots.append(step.lot.pk)
        session.save(update_fields=["skipped_lots"])


def finish(session):
    from django.utils import timezone

    session.finished_at = timezone.now()
    session.save(update_fields=["finished_at"])


def unpick(order: SalesOrder):
    """Put an order back to nothing picked (e.g. picked into the wrong tray)."""
    order.lines.update(picked_quantity=0)

