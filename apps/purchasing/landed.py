"""Fair cost per piece: what a purchase really cost, spread over its pieces.

A line's cost per piece (EUR excl. VAT, what FIFO uses) is

    price paid per piece (purchase currency) x exchange rate  +  its share of the extra costs (EUR)

* Price paid: typed, or kept from the import (BrickStore, order, invoice). Lines without one share what is left of
  the goods on the invoice. A line put in stock keeps the price it got, so a later receipt only shares what is left.
* Extra costs (shipping, payment fee, customs, travel): each one is spread over the whole purchase or over one
  receipt, every time over all its lines, also those already in stock.
* The key (per purchase, else Settings › Inventory): selling price, market value, equally per piece, or weight.
* Exchange rate: typed on the purchase, else the ECB rate of the purchase date.

compute() only calculates; apply() writes the costs. Costs in stock that change go through
costs.correct_batch_cost, so each change is logged and sold pieces follow.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from django.db import transaction

from .allocation import QUANT, allocate
from .models import Purchase, PurchaseLine

TOLERANCE = Decimal("0.0001")


class NeedsReason(ValueError):
    """Costs in stock would change: show them and ask why."""

    def __init__(self, changes):
        super().__init__("Costs in stock change: say why")
        self.changes = changes


@dataclass
class LineCost:
    line: PurchaseLine
    paid: Decimal | None  # per piece, purchase currency
    spread: bool  # paid is a share of the invoice, not typed
    extra: Decimal  # per piece, EUR
    cost: Decimal | None  # per piece, EUR (paid x rate + extra)


@dataclass
class Plan:
    purchase: Purchase
    key: str
    rate: Decimal | None
    rate_note: str
    lines: list[LineCost] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    extras_eur: Decimal = Decimal(0)

    def by_line(self) -> dict[int, LineCost]:
        return {c.line.pk: c for c in self.lines}

    @property
    def goods(self) -> Decimal:
        """What the lines were paid, purchase currency."""
        return sum((c.paid * c.line.quantity for c in self.lines if c.paid is not None), Decimal(0))

    @property
    def total_eur(self) -> Decimal:
        return sum((c.cost * c.line.quantity for c in self.lines if c.cost is not None), Decimal(0))

    def changes(self) -> list[dict]:
        """Lines in stock whose batch would get another cost."""
        out = []
        for c in self.lines:
            batch = getattr(c.line, "stock_batch", None)
            if batch is None or c.cost is None or batch.unit_cost is None:
                continue
            if abs(c.cost - batch.unit_cost) >= TOLERANCE:
                from .costs import moved_out

                sold = batch.quantity_received - batch.quantity_remaining - moved_out(batch)
                out.append({"line": c.line, "batch": batch, "old": batch.unit_cost, "new": c.cost,
                            "diff": c.cost - batch.unit_cost, "sold": sold,
                            "profit": -(c.cost - batch.unit_cost) * sold})
        return out


def spread_key(purchase: Purchase) -> str:
    from apps.inventory.models import InventorySettings

    return purchase.cost_spread or InventorySettings.current().cost_spread


def key_label(key: str) -> str:
    from apps.inventory.models import InventorySettings

    return dict(InventorySettings.CostSpread.choices).get(key, key)


def exchange_rate(purchase: Purchase) -> tuple[Decimal | None, str]:
    """EUR for 1 unit of the purchase currency, and where it comes from."""
    from apps.core.fx import rate_on

    if purchase.currency == "EUR":
        return Decimal(1), ""
    if purchase.fx_rate:
        return purchase.fx_rate, "typed"
    on = purchase.purchase_date or date.today()
    rate = rate_on(purchase.currency, on)
    return rate, (f"ECB {on:%d/%m/%Y}" if rate else "")


def _market_values(lines) -> dict:
    """BrickLink 6-month sold average per (item, colour, condition): the price formula's market, else worldwide."""
    from apps.channels.models import MarketInfo
    from apps.inventory.models import PricingFormula

    market = PricingFormula.current().market
    out = {}
    rows = (MarketInfo.objects.filter(kind="sold", market__in={market, ""}, item_id__in={l.item_id for l in lines})
            .values("item_id", "color_id", "condition", "market", "data"))
    for r in sorted(rows, key=lambda r: r["market"] != market):  # the formula's market first
        k = (r["item_id"], r["color_id"], r["condition"])
        avg = (r["data"] or {}).get("qty_avg_price")
        if k not in out and avg not in (None, "", 0, "0"):
            out[k] = Decimal(str(avg))
    return out


def _lot_prices(lines) -> dict:
    """Price of the active lot each line goes into (its batch's lot once in stock)."""
    from apps.inventory.models import Lot

    out = {}
    lots = Lot.objects.filter(item_id__in={l.item_id for l in lines}, status=Lot.Status.ACTIVE,
                              for_part_out=False).order_by("id")
    for lot in lots.values("item_id", "color_id", "condition", "completeness", "price"):
        out.setdefault((lot["item_id"], lot["color_id"], lot["condition"], lot["completeness"]), lot["price"])
    return out


def weights(lines: list[PurchaseLine], key: str, cache: dict) -> list[Decimal]:
    """The per-piece basis to spread by. Raises ValueError naming the lines that have none."""
    from apps.inventory.models import InventorySettings

    CS = InventorySettings.CostSpread
    if key == CS.EQUAL:
        return [Decimal(1)] * len(lines)
    if key == CS.WEIGHT:
        missing = [l for l in lines if not l.item.weight_g]
        if missing:
            raise ValueError("No weight in the catalogue for " + _names(missing) + ": spread another way")
        return [Decimal(l.item.weight_g) for l in lines]
    if key == CS.GUIDE and "market" not in cache:
        cache["market"] = _market_values(cache["all"])
    if "lots" not in cache:
        cache["lots"] = _lot_prices(cache["all"])
    out, missing = [], []
    for l in lines:
        price = cache["market"].get((l.item_id, l.color_id, l.condition)) if key == CS.GUIDE else None
        if price is None:
            price = l.sell_price
        if price is None:
            batch = getattr(l, "stock_batch", None)
            price = batch.lot.price if batch else cache["lots"].get((l.item_id, l.color_id, l.condition, l.completeness))
        if price is None:
            missing.append(l)
        out.append(price)
    if missing:
        raise ValueError("No selling price to spread by for " + _names(missing)
                         + ": fill in a selling price, or spread by weight or equally (Details tab)")
    return out


def _names(lines) -> str:
    names = ", ".join(f"{l.item.item_type}{l.item.number}" for l in lines[:8])
    return names + (f" and {len(lines) - 8} more" if len(lines) > 8 else "")


def compute(purchase: Purchase) -> Plan:
    rate, note = exchange_rate(purchase)
    key = spread_key(purchase)
    plan = Plan(purchase=purchase, key=key, rate=rate, rate_note=note)
    lines = list(purchase.lines.filter(included=True).select_related("item", "color", "stock_batch__lot")
                 .order_by("receipt_no", "id"))
    cache = {"all": lines}
    if rate is None:
        plan.problems.append(f"No ECB rate for {purchase.currency}: type the exchange rate.")

    paid = {l.pk: l.price_paid for l in lines}
    spread = set()
    open_ = [l for l in lines if l.price_paid is None]
    if purchase.invoice_total is not None and lines:
        known = sum((l.price_paid * l.quantity for l in lines if l.price_paid is not None), Decimal(0))
        left = purchase.invoice_total - known
        slack = Decimal("0.01") + Decimal("0.00005") * sum(l.quantity for l in lines)
        if open_:
            if left < -slack:
                plan.problems.append(f"The prices typed add up to {known:.2f} {purchase.currency}, more than the "
                                     f"goods on the invoice ({purchase.invoice_total:.2f}).")
            else:
                try:
                    shares = allocate(max(left, Decimal(0)), weights(open_, key, cache), [l.quantity for l in open_])
                except ValueError as exc:
                    plan.problems.append(f"The invoice can't be spread: {exc}.")
                else:
                    for l, share in zip(open_, shares):
                        paid[l.pk] = share
                        spread.add(l.pk)
        elif abs(left) > slack:
            plan.problems.append(f"The lines add up to {known:.2f} {purchase.currency}, the goods on the invoice "
                                 f"are {purchase.invoice_total:.2f}. Change a price, the invoice, or spread it again.")

    extra = {l.pk: Decimal(0) for l in lines}
    for cost in purchase.extra_costs.all():
        scope = [l for l in lines if cost.receipt_no is None or l.receipt_no == cost.receipt_no]
        what = cost.get_kind_display() if not cost.description else cost.description
        if not scope:
            plan.problems.append(f"{what}: receipt {cost.receipt_no} has no lines to carry it.")
            continue
        if rate is None or not cost.amount:
            continue
        amount = (cost.amount * rate).quantize(QUANT)
        try:
            shares = allocate(amount, weights(scope, key, cache), [l.quantity for l in scope])
        except ValueError as exc:
            plan.problems.append(f"{what} can't be spread: {exc}.")
            continue
        plan.extras_eur += amount
        for l, share in zip(scope, shares):
            extra[l.pk] += share

    for l in lines:
        p = paid[l.pk]
        cost = (p * rate + extra[l.pk]).quantize(QUANT) if p is not None and rate is not None else None
        plan.lines.append(LineCost(line=l, paid=p, spread=l.pk in spread, extra=extra[l.pk], cost=cost))
    return plan


AUTO_REASON = "Extra costs shared again: the lines of the purchase changed"


@transaction.atomic
def apply(plan: Plan, *, reason: str = "", user=None, freeze: set[int] | None = None) -> int:
    """Write the plan: lines not in stock get their cost; batches in stock that change are corrected with the
    reason (none given: NeedsReason). `freeze`: line ids being put in stock now, which keep the share of the
    invoice they got. Returns how many batches changed."""
    from .costs import correct_batch_cost

    changes = plan.changes()
    if changes and not reason.strip():
        raise NeedsReason(changes)
    freeze = freeze or set()
    changed = 0
    for c in plan.lines:
        line = c.line
        batch = getattr(line, "stock_batch", None)
        if batch is not None and c.cost is not None and batch.unit_cost is not None \
                and abs(c.cost - batch.unit_cost) >= TOLERANCE:
            changed += correct_batch_cost(batch, c.cost, reason=reason, user=user)
        fields = {"unit_cost": c.cost, "extra_cost": c.extra}
        if batch is not None or line.pk in freeze:  # in stock: the share of the invoice it got stays its price
            fields["price_paid"] = c.paid
        if batch is not None and c.cost is None:
            fields.pop("unit_cost")
        new = {k: v for k, v in fields.items() if getattr(line, k) != v}
        if new:
            PurchaseLine.objects.filter(pk=line.pk).update(**new)
            for k, v in new.items():
                setattr(line, k, v)
    return changed


def apply_auto(purchase: Purchase, user=None) -> int:
    """After lines come or go (a receipt added, removed or put in stock): costs follow without asking, logged."""
    if purchase.status == Purchase.Status.IMPORTED:
        return 0
    return apply(compute(purchase), reason=AUTO_REASON, user=user)


def money_state(purchase: Purchase) -> tuple:
    """What the person can change that moves costs: compare before and after a save."""
    lines = tuple(purchase.lines.order_by("id").values_list("id", "price_paid"))
    extras = tuple(purchase.extra_costs.order_by("id").values_list("id", "kind", "amount", "receipt_no"))
    return (purchase.invoice_total, purchase.currency, purchase.fx_rate, purchase.cost_spread,
            purchase.purchase_date if purchase.currency != "EUR" else None, lines, extras)
