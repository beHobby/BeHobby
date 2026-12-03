"""The shop's price formula (Yves, 2 Dec 2026).

Price = BrickLink 6-month sold average (quantity-weighted, same condition, the formula's market)
        x a percentage that follows the months of stock on the market.

Months of stock = quantity for sale now / quantity sold per month (6-month sales / 6). Few months means
the item sells out fast, so we ask more than the market; years of stock means overstock, so we go below it.
Between the points the percentage follows a straight line on a log scale of months, so 12 -> 24 months
moves as much as 24 -> 48 and a small market change never makes the price jump.

Safety rules:
- fewer sales than `min_sales` in the market: use the worldwide figures, if cached; else no suggestion;
- never below the lot's min price, cost + minimum markup (VAT added), or the minimum per piece;
- locked lots (e.g. sets with a fixed price) are skipped.

Bricqer still sets the prices of the lots it manages (shadow mode): for those the suggestion is shown
and can be exported, but applying only changes lots BeSync manages.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.fields.json import KT

from apps.catalog.models import ItemType
from apps.core.vat import factor as vat_factor

from .models import Lot, LotPriceHistory, PricingFormula, StockBatch

FIGS_SETS = {ItemType.MINIFIG, ItemType.SET}
PRICED_TYPES = {ItemType.PART, ItemType.GEAR, ItemType.BOOK, ItemType.INSTRUCTION, ItemType.ORIGINAL_BOX,
                ItemType.MINIFIG, ItemType.SET}
CENT = Decimal("0.01")
SOURCE = "price formula"


def points_for(formula: PricingFormula, item_type: str) -> list[tuple[float, float]]:
    raw = formula.figs_sets_points if item_type in FIGS_SETS else formula.parts_points
    return sorted((float(m), float(p)) for m, p in raw)


def percent_for(months: float, points: list[tuple[float, float]]) -> float:
    """% vs the market for this many months of stock (log-scale line between the points, flat outside)."""
    if not points:
        return 0.0
    if months <= points[0][0]:
        return points[0][1]
    if months >= points[-1][0]:
        return points[-1][1]
    for (m1, p1), (m2, p2) in zip(points, points[1:]):
        if m1 <= months <= m2:
            if m1 <= 0 or m2 == m1:
                return p2
            t = (math.log(months) - math.log(m1)) / (math.log(m2) - math.log(m1))
            return p1 + (p2 - p1) * t
    return points[-1][1]


@dataclass
class Guide:
    times_sold: int
    sold_qty: int
    sold_avg: Decimal | None
    stock_qty: int
    market: str


@dataclass
class Suggestion:
    lot: Lot
    price: Decimal | None = None
    months: float | None = None
    percent: float | None = None
    base: Decimal | None = None
    guide: Guide | None = None
    floor: str = ""  # which floor won: "min price", "cost", "per piece"
    market_price: Decimal | None = None  # market average x the %, before any floor
    skipped: str = ""  # why there is no suggestion
    avg_cost: Decimal | None = None

    @property
    def change_pct(self) -> float | None:
        if self.price is None or not self.lot.price:
            return None
        return float((self.price - self.lot.price) / self.lot.price * 100)

    @property
    def changes(self) -> bool:
        return self.price is not None and self.price != self.lot.price


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _dec(v) -> Decimal | None:
    try:
        return Decimal(str(v)) if v not in (None, "") else None
    except Exception:
        return None


def load_guides(lots: list[Lot], markets: set[str]) -> dict:
    """{(item_id, color_id, condition, market): Guide} from the cache, reading only the needed JSON keys."""
    from apps.channels.models import MarketInfo

    item_ids = {lot.item_id for lot in lots}
    rows = (MarketInfo.objects.filter(item_id__in=item_ids, kind__in=("sold", "stock"), market__in=markets)
            .annotate(tq=KT("data__total_quantity"), uq=KT("data__unit_quantity"), qa=KT("data__qty_avg_price"))
            .values("item_id", "color_id", "condition", "market", "kind", "tq", "uq", "qa"))
    parts: dict = {}
    for r in rows:
        parts.setdefault((r["item_id"], r["color_id"], r["condition"], r["market"]), {})[r["kind"]] = r
    out = {}
    for key, kinds in parts.items():
        if "sold" not in kinds or "stock" not in kinds:
            continue
        sold, stock = kinds["sold"], kinds["stock"]
        out[key] = Guide(times_sold=_int(sold["uq"]), sold_qty=_int(sold["tq"]), sold_avg=_dec(sold["qa"]),
                         stock_qty=_int(stock["tq"]), market=key[3])
    return out


def load_costs(lots: list[Lot]) -> dict[int, tuple[int, Decimal | None]]:
    """{lot id: (pieces in stock, average FIFO unit cost of the costed pieces)}."""
    out = {}
    rows = (StockBatch.objects.filter(lot__in=lots, quantity_remaining__gt=0).values("lot_id")
            .annotate(q=Sum("quantity_remaining"),
                      cq=Sum("quantity_remaining", filter=Q(unit_cost__isnull=False)),
                      cv=Sum(F("quantity_remaining") * F("unit_cost"), filter=Q(unit_cost__isnull=False))))
    for r in rows:
        avg = (r["cv"] / r["cq"]) if r["cq"] else None
        out[r["lot_id"]] = (r["q"] or 0, avg)
    return out


def _key(lot: Lot, market: str):
    color = lot.color_id if lot.item.item_type == ItemType.PART else 0
    return (lot.item_id, color, lot.condition, market)


def suggest(lot: Lot, formula: PricingFormula, guides: dict, avg_cost: Decimal | None,
            ignore_lock: bool = False) -> Suggestion:
    """`ignore_lock` still computes a locked lot's price (the lot page shows it); runs that apply prices skip them."""
    s = Suggestion(lot=lot, avg_cost=avg_cost)
    if lot.price_locked and not ignore_lock:
        s.skipped = "locked"
        return s
    if lot.item.item_type not in PRICED_TYPES:
        s.skipped = "type not priced"
        return s
    guide = guides.get(_key(lot, formula.market))
    if guide is None:
        s.skipped = "no price guide yet"
        return s
    if guide.times_sold < formula.min_sales and formula.market:
        world = guides.get(_key(lot, ""))
        if world and world.times_sold >= formula.min_sales:
            guide = world
        else:
            s.guide = guide
            s.skipped = "too few sales"
            return s
    s.guide = guide
    if not guide.sold_qty or not guide.sold_avg:
        s.skipped = "too few sales"
        return s
    s.months = guide.stock_qty / (guide.sold_qty / 6)
    s.percent = percent_for(s.months, points_for(formula, lot.item.item_type))
    s.base = guide.sold_avg
    price = (guide.sold_avg * Decimal(str(1 + s.percent / 100))).quantize(CENT, rounding=ROUND_HALF_EVEN)
    s.market_price = price
    floors = [("per piece", Decimal(str(formula.min_piece_price)))]
    if lot.min_price:
        floors.append(("min price", lot.min_price))
    if avg_cost is not None:
        cost_floor = avg_cost * (1 + Decimal(str(formula.min_markup_pct)) / 100) * vat_factor()
        floors.append(("cost", cost_floor.quantize(CENT, rounding="ROUND_CEILING")))
    for name, value in floors:
        if value is not None and price < value:
            price, s.floor = Decimal(value).quantize(CENT, rounding="ROUND_CEILING"), name
    s.price = price
    return s


@dataclass
class Run:
    formula: PricingFormula
    suggestions: list[Suggestion] = field(default_factory=list)

    @property
    def changes(self) -> list[Suggestion]:
        return [s for s in self.suggestions if s.changes]

    def count(self, reason: str) -> int:
        return sum(1 for s in self.suggestions if s.skipped == reason)


def run(formula: PricingFormula | None = None, lots=None, ignore_lock: bool = False) -> Run:
    """Suggestions for every active lot with stock (or the given lots)."""
    formula = formula or PricingFormula.current()
    if lots is None:
        lots = Lot.objects.filter(status=Lot.Status.ACTIVE, batches__quantity_remaining__gt=0).distinct()
    lots = list(lots.select_related("item", "color") if hasattr(lots, "select_related") else lots)
    costs = load_costs(lots)
    guides = load_guides(lots, {formula.market, ""})
    out = Run(formula=formula)
    for lot in lots:
        qty, avg = costs.get(lot.pk, (0, None))
        lot.qty = qty
        out.suggestions.append(suggest(lot, formula, guides, avg, ignore_lock=ignore_lock))
    return out


SMART_FIELDS = ["smart_price", "smart_skipped", "guide_avg", "guide_str", "smart_at"]


def smart_values(s: Suggestion) -> dict:
    g = s.guide
    total = (g.sold_qty + g.stock_qty) if g else 0
    return {"smart_price": s.price, "smart_skipped": (s.skipped or "")[:30],
            "guide_avg": g.sold_avg.quantize(Decimal("0.0001")) if g and g.sold_avg is not None else None,
            "guide_str": min(round(100 * g.sold_qty / total), 100) if total else None}


def store(suggestions: list[Suggestion], only_changed: bool = False) -> int:
    """Keep each lot's suggestion on the lot (for filtering and sorting the Inventory list)."""
    from django.utils import timezone

    now, todo = timezone.now(), []
    for s in suggestions:
        values = smart_values(s)
        if only_changed and all(getattr(s.lot, k, None) == v for k, v in values.items()):
            continue
        for k, v in values.items():
            setattr(s.lot, k, v)
        s.lot.smart_at = now
        todo.append(s.lot)
    Lot.objects.bulk_update(todo, SMART_FIELDS, batch_size=500)
    return len(todo)


def store_all(formula: PricingFormula | None = None) -> int:
    """Work out and keep the suggestion of every active lot with stock (nightly, and after a formula change).
    Lots that are sold out or archived lose theirs."""
    result = run(formula, ignore_lock=True)
    done = store(result.suggestions)
    Lot.objects.exclude(pk__in=[s.lot.pk for s in result.suggestions]).exclude(smart_at=None).update(
        smart_price=None, smart_skipped="", guide_avg=None, guide_str=None, smart_at=None)
    return done


@transaction.atomic
def apply(suggestions: list[Suggestion]) -> int:
    """Set the suggested prices on lots BeSync manages, log them, and queue the marketplaces."""
    from apps.channels.outbox import queue_lot

    done = 0
    for s in suggestions:
        lot = s.lot
        if not s.changes or lot.managed_by != Lot.ManagedBy.OWN or lot.price_locked:
            continue
        LotPriceHistory.objects.create(lot=lot, old_price=lot.price, new_price=s.price, source=SOURCE)
        lot.price = s.price
        lot.save(update_fields=["price", "updated_at"])
        queue_lot(lot)
        done += 1
    return done


def refresh_queue(formula: PricingFormula, now=None) -> list[tuple]:
    """Price guide keys (item, colour, condition) to fetch for the formula's market: missing first, then oldest."""
    from datetime import timedelta

    from django.utils import timezone

    from apps.channels.models import MarketInfo

    now = now or timezone.now()
    lots = (Lot.objects.filter(status=Lot.Status.ACTIVE, price_locked=False, batches__quantity_remaining__gt=0,
                               item__item_type__in=[t.value for t in PRICED_TYPES])
            .select_related("item").distinct())
    wanted = {}
    for lot in lots:
        key = _key(lot, formula.market)
        wanted[key[:3]] = lot.item
    fetched = {}
    for r in (MarketInfo.objects.filter(kind__in=("sold", "stock"), market=formula.market,
                                        item_id__in={k[0] for k in wanted})
              .values("item_id", "color_id", "condition", "fetched_at")):
        k = (r["item_id"], r["color_id"], r["condition"])
        fetched[k] = min(fetched.get(k, r["fetched_at"]), r["fetched_at"])
    cutoff = now - timedelta(days=formula.max_age_days)
    todo = [(fetched.get(k), k, item) for k, item in wanted.items() if fetched.get(k) is None or fetched[k] < cutoff]
    todo.sort(key=lambda t: (t[0] is not None, t[0] or now))
    return [(item, k[1], k[2]) for _, k, item in todo]


@dataclass
class RefreshResult:
    fetched: int = 0
    world: int = 0
    failed: int = 0
    calls: int = 0
    left: int = 0
    stopped: str = ""


def refresh_guides(formula: PricingFormula | None = None, max_calls: int | None = None, adapter=None) -> RefreshResult:
    """Fetch the sold and for-sale price guides (2 BrickLink calls) for the lots that need them, within
    `max_calls`. When the market has too few sales, the worldwide guides are fetched too (2 more calls)."""
    from apps.channels import market as mk
    from django.utils import timezone

    from apps.channels.http import ChannelError, ChannelUnavailable
    from apps.channels.models import MarketInfo

    formula = formula or PricingFormula.current()
    budget = formula.daily_refresh_calls if max_calls is None else max_calls
    todo = refresh_queue(formula)
    out = RefreshResult(left=len(todo))
    for item, color_id, condition in todo:
        if out.calls + 2 > budget:
            out.stopped = "call limit"
            break
        try:
            rows = mk.refresh(item, color_id, condition, adapter=adapter, market=formula.market,
                              kinds=("sold", "stock"))
            out.calls += 2
            out.fetched += 1
            out.left -= 1
            sold = rows.get("sold")
            if (formula.market and sold and _int(sold.data.get("unit_quantity")) < formula.min_sales
                    and out.calls + 2 <= budget):
                mk.refresh(item, color_id, condition, adapter=adapter, market="", kinds=("sold", "stock"))
                out.calls += 2
                out.world += 1
        except (ChannelUnavailable, mk.MarketUnavailable) as exc:
            out.stopped = str(exc)
            break
        except ChannelError:
            # BrickLink doesn't know the item (e.g. an old number): remember the try, so it waits until next cycle.
            out.calls += 2
            out.failed += 1
            out.left -= 1
            for kind in ("sold", "stock"):
                MarketInfo.objects.update_or_create(item=item, color_id=color_id, condition=condition, kind=kind,
                                                    market=formula.market,
                                                    defaults={"data": {}, "fetched_at": timezone.now()})
    return out
