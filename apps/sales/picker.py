"""The picking screens: choose orders, walk the shelves once for all of them, then pack and ship.

Only paid orders ("to pick") with something left to pick can be picked; an order picked only
partly stays in that list, marked incomplete. Each order in a pick gets a letter and a colour
(A red, B blue...) so its items are easy to tell apart on the screen and in the trays.
"""

from dataclasses import dataclass, field
from string import ascii_uppercase

from django.db import transaction
from django.db.models import F, Prefetch, Sum
from django.utils import timezone

from apps.inventory.models import Lot

from .models import OrderLine, PickerSettings, PickSession, SalesOrder
from .picking import _describe, bins_for

OPEN = [SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED]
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
    return qs.select_related("channel", "customer", "shipping_address__country", "billing_address__country").prefetch_related("payments", "messages",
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
    seconds: int = 0  # estimated pick time
    missing: bool = False  # stock on the shelf can't cover all paid orders for one of its lots
    route_lots: int = 0  # lots left to pick that are in the user's route (Picker page)
    weight: float = 0
    route_value: object = 0

    @property
    def minutes(self):
        return max(round(self.seconds / 60), 1) if self.seconds else 0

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


def order_groups(user=None) -> dict[str, list[OrderCard]]:
    """Open orders by stage, in process order: waiting for payment, on hold (e.g. pre-orders), to pick (paid),
    picked (to pack), packed (to ship)."""
    groups = {"waiting": [], "on_hold": [], "to_pick": [], "to_pack": [], "packed": []}
    per_lot = seconds_per_lot(user)
    short_lots = set(missing_stock())
    S = SalesOrder.Status
    for order in _orders(SalesOrder.objects.filter(
            status__in=[S.AWAITING_PAYMENT, S.TO_PICK, S.PACKED], archived_at=None).order_by("-ordered_at", "-pk")):  # newest first (Yves 6 Dec)
        card = _card(order)
        if order.status == S.AWAITING_PAYMENT:
            groups["waiting"].append(card)
        elif order.hold_reason and order.status == S.TO_PICK:
            groups["on_hold"].append(card)
        elif order.status == S.PACKED:
            groups["packed"].append(card)
        elif card.to_pick > 0:
            open_lines = [l for l in order.lines.all() if l.to_pick]
            card.seconds = round(per_lot * len(open_lines))
            card.missing = any(l.lot_id in short_lots for l in open_lines)
            groups["to_pick"].append(card)
        else:
            groups["to_pack"].append(card)
    return groups


def pickable(order_ids, any_open: bool = False) -> list[SalesOrder]:
    """Paid orders, not on hold, with something left to pick. any_open: also unpaid and on hold orders, chosen
    on purpose (e.g. a buyer who collects and pays at the door)."""
    S = SalesOrder.Status
    qs = SalesOrder.objects.filter(pk__in=order_ids)
    qs = qs.filter(status__in=[S.AWAITING_PAYMENT, S.TO_PICK]) if any_open else qs.filter(status=S.TO_PICK, hold_reason="")
    return [o for o in _orders(qs) if _card(o).to_pick > 0]


def start(order_ids, user=None, slots: dict | None = None, any_open: bool = False) -> PickSession | None:
    """slots: {order id: place on the picking table}, as the picker chose them by selecting orders one by one.
    Without it, orders get A, B, C… by order number."""
    orders = pickable(order_ids, any_open)
    if not orders:
        return None
    keep = {}
    for o in orders:
        slot = (slots or {}).get(o.pk)
        if isinstance(slot, int) and slot >= 0 and slot not in keep.values():
            keep[str(o.pk)] = slot
    session = PickSession.objects.create(user=user if user and user.is_authenticated else None, slots=keep)
    session.orders.set(orders)
    return session


def parse_slots(text: str) -> dict[int, int]:
    """"12:0,15:1" -> {12: 0, 15: 1} (from the Picker page)."""
    out = {}
    for part in (text or "").split(","):
        oid, _, slot = part.partition(":")
        if oid.strip().isdigit() and slot.strip().isdigit():
            out[int(oid)] = int(slot)
    return out


def session_orders(session, labels=PickerSettings.Labels.LETTERS) -> list[tuple[SalesOrder, str, str]]:
    """[(order, label, colour)]: the places chosen on the Picker page, else by order number."""
    orders = list(_orders(session.orders.all().order_by("number")))
    slots = {int(k): v for k, v in (session.slots or {}).items()}
    used = set(slots.values())
    free = (i for i in range(len(orders) + len(used) + 1) if i not in used)
    placed = [(slots[o.pk] if o.pk in slots else next(free), o) for o in orders]
    placed.sort(key=lambda p: p[0])
    return [(o, letter_for(i, labels), COLORS[i % len(COLORS)]) for i, o in placed]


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
    hidden: bool = False  # outside the user's condition / bin filter: left for another pick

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


def steps(session, labels=PickerSettings.Labels.LETTERS, prefs: PickerSettings | None = None) -> list[Step]:
    """One step per lot, in bin order, holding the lines of every order in the pick.

    With a condition or bin filter in the user's settings, other lots are marked hidden: they aren't
    asked in this pick and stay to pick (not incomplete) for a later one.
    """
    ordered = session_orders(session, labels)
    lines = [(l, o, letter, colour) for o, letter, colour in ordered for l in o.lines.all() if l.lot_id]
    bins = bins_for({l.lot_id for l, *_ in lines})
    by_lot: dict[int, Step] = {}
    for line, order, letter, colour in lines:
        if line.lot_id not in by_lot:
            by_lot[line.lot_id] = Step(lot=line.lot, **_describe(line, bins))
        by_lot[line.lot_id].rows.append(Row(line, order, letter, colour))
    if prefs is not None and prefs.filtered:
        prefixes = prefs.bin_prefixes()
        for step in by_lot.values():
            codes = [c.strip().upper() for c in step.bins.split(",")]
            step.hidden = bool((prefs.condition and step.lot.condition != prefs.condition)
                               or (prefixes and not any(c.startswith(p) for c in codes for p in prefixes)))
    reverse = bool(prefs and prefs.reverse_route)
    return sorted(by_lot.values(), key=lambda s: (s.sort_key, s.item), reverse=reverse)


def in_route(prefs: PickerSettings, condition: str, bins: str) -> bool:
    """Is a lot in this user's route (condition and bin filters)?"""
    if prefs.condition and condition != prefs.condition:
        return False
    prefixes = prefs.bin_prefixes()
    codes = [c.strip().upper() for c in bins.split(",")]
    return not prefixes or any(c.startswith(p) for c in codes for p in prefixes)


def picker_cards(user, prefs: PickerSettings, show: str = "pickable", country: str = "", sort: str = "date",
                 q: str = "") -> list[OrderCard]:
    """The orders on the Picker page: paid orders with something to pick (and on hold ones with show=all),
    with weight, time and the lots in the user's route."""
    groups = order_groups(user)
    cards = groups["to_pick"] + (groups["waiting"] + groups["on_hold"] if show == "all" else [])
    if country:
        cards = [c for c in cards if c.order.country_code == country]
    if q:
        q = q.lower()
        cards = [c for c in cards if q in f"{c.order.number} {c.order.channel_order_ref} {c.order.buyer_name}".lower()]
    open_lines = {c.order.pk: [l for l in c.order.lines.all() if l.to_pick] for c in cards}
    bins = bins_for({l.lot_id for lines in open_lines.values() for l in lines})
    per_lot = seconds_per_lot(user)
    kept = []
    for c in cards:
        lines = open_lines[c.order.pk]
        route = [l for l in lines
                 if in_route(prefs, l.lot.condition, ", ".join(b.code for b in bins.get(l.lot_id, [])))]
        c.route_lots = len(route)
        c.weight = sum((l.lot.item.weight_g or 0) * l.to_pick for l in route)
        c.route_value = sum((l.unit_price * l.to_pick for l in route), 0)
        c.seconds = round(per_lot * len(route))
        if route or (show == "all" and not c.order.status == SalesOrder.Status.TO_PICK):
            kept.append(c)
    keys = {"date": lambda c: c.order.ordered_at, "date_desc": lambda c: c.order.ordered_at,
            "lots": lambda c: -c.route_lots, "platform": lambda c: (str(c.order.channel), c.order.ordered_at),
            "country": lambda c: (c.order.country_code, c.order.ordered_at)}
    kept.sort(key=keys.get(sort, keys["date"]), reverse=sort == "date_desc")
    return kept


def current(session, all_steps=None) -> Step | None:
    """The first step with something left to pick that wasn't skipped."""
    for step in all_steps if all_steps is not None else steps(session):
        if not step.done and not step.hidden and step.lot.pk not in session.skipped_lots:
            return step
    return None


MAX_STEP_SECONDS = 600  # longer gaps are breaks, not picking
DEFAULT_SECONDS_PER_LOT = 30


def _tick(session, record: bool):
    now = timezone.now()
    if record:
        seconds = (now - (session.last_step_at or session.started_at)).total_seconds()
        if 0 < seconds <= MAX_STEP_SECONDS:
            session.timings.append(round(seconds))
    session.last_step_at = now
    session.save(update_fields=["timings", "last_step_at"])


def seconds_per_lot(user=None) -> float:
    """Average time per lot from this user's last picks (or everyone's), learning as you pick."""
    qs = PickSession.objects.exclude(timings=[]).order_by("-started_at")
    if user is not None and getattr(user, "is_authenticated", False) and qs.filter(user=user).exists():
        qs = qs.filter(user=user)
    times = [t for timings in qs.values_list("timings", flat=True)[:30] for t in timings]
    return sum(times) / len(times) if times else DEFAULT_SECONDS_PER_LOT


def missing_stock() -> dict[int, tuple]:
    """lot id -> (lot, units still to pick for paid orders, units that should be on the shelf) when short."""
    from apps.inventory.models import Lot

    need = dict(OrderLine.objects.filter(order__status=SalesOrder.Status.TO_PICK, order__archived_at=None,
                                         lot__isnull=False, picked_quantity__lt=F("quantity"))
                .values("lot_id").annotate(n=Sum(F("quantity") - F("picked_quantity"))).values_list("lot_id", "n"))
    if not need:
        return {}
    trays = dict(OrderLine.objects.filter(lot_id__in=need, order__status__in=OPEN, costs__isnull=True)
                 .values("lot_id").annotate(n=Sum("picked_quantity")).values_list("lot_id", "n"))
    out = {}
    for lot in Lot.objects.filter(pk__in=need).select_related("item", "color").annotate(
            stock=Sum("batches__quantity_remaining")):
        shelf = (lot.stock or 0) - (trays.get(lot.pk) or 0)
        if need[lot.pk] > shelf:
            out[lot.pk] = (lot, need[lot.pk], max(shelf, 0))
    return out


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
    _tick(session, record=True)


def skip(session, step: Step):
    for row in step.rows:
        if row.line.to_pick and not row.line.short_picked:
            row.line.short_picked = True
            row.line.save(update_fields=["short_picked"])
    if step.lot.pk not in session.skipped_lots:
        session.skipped_lots.append(step.lot.pk)
        session.save(update_fields=["skipped_lots"])
    _tick(session, record=False)


def finish(session):
    """End the session (also used to stop one half-way). What was picked stays picked."""
    session.finished_at = timezone.now()
    session.paused_at = None
    session.save(update_fields=["finished_at", "paused_at"])


def leave(session):
    """Step out of the pick screen: the clock stops until the session is opened again."""
    if session.finished_at is None and session.paused_at is None:
        session.paused_at = timezone.now()
        session.save(update_fields=["paused_at"])


def come_back(session):
    """Opening a paused session restarts the clock, so the time away is never counted as picking."""
    if session.paused_at is not None:
        session.paused_at = None
        session.last_step_at = timezone.now()
        session.save(update_fields=["paused_at", "last_step_at"])


def unpick(order: SalesOrder):
    """Put an order back to nothing picked (e.g. picked into the wrong tray)."""
    order.lines.update(picked_quantity=0, short_picked=False)


# --- Options while picking a lot -------------------------------------------------------------------------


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
                            reason=reason or ("Left in location after picking" if mode == "left" else "Total corrected"))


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
                                              reason=f"Location audit {location.code}")))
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

