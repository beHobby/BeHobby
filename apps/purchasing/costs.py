"""Correcting costs after stock is in: one batch, or a whole purchase spread again.

Every change is a CostAdjustment row (old cost, new cost, reason, who). The purchase line follows
the batch, and units already sold from that batch get the corrected cost too, so past margins are
right as well. Quantities never change here.
"""

from decimal import Decimal

from django.db import transaction

from apps.inventory.models import CostAdjustment, StockBatch

from .allocation import allocate
from .models import Purchase


class CostError(ValueError):
    pass


@transaction.atomic
def correct_batch_cost(batch: StockBatch, new_cost: Decimal, *, reason: str, user=None) -> bool:
    """Returns False when the cost was already this."""
    if new_cost is None or new_cost < 0:
        raise CostError("Enter a cost of 0 or more")
    if not reason.strip():
        raise CostError("Say why the cost changes")
    batch = StockBatch.objects.select_for_update().get(pk=batch.pk)
    new_cost = Decimal(new_cost).quantize(Decimal("0.0001"))
    if batch.unit_cost == new_cost:
        return False
    CostAdjustment.objects.create(batch=batch, old_unit_cost=batch.unit_cost, new_unit_cost=new_cost,
                                  reason=reason.strip()[:300], user=user)
    batch.unit_cost = new_cost
    batch.save(update_fields=["unit_cost", "updated_at"])
    if batch.purchase_line_id:
        type(batch.purchase_line).objects.filter(pk=batch.purchase_line_id).update(unit_cost=new_cost)
    from apps.sales.models import OrderLineCost  # sales depends on inventory, not the other way round

    OrderLineCost.objects.filter(batch=batch).update(unit_cost=new_cost)
    return True


@transaction.atomic
def respread_purchase(purchase: Purchase, total: Decimal, *, reason: str, user=None) -> int:
    """Spread `total` (EUR excl. VAT) again over a purchase, by selling price: the batches in stock (each change
    logged) and, on a purchase partly in stock, the lines still waiting too.

    Fixes Bricqer's 'every part of a part-out costs the same': a 2 x 4 brick and a printed tile
    now carry cost in proportion to what they sell for. Returns how many batches changed.
    """
    if purchase.status not in (Purchase.Status.POSTED, Purchase.Status.IMPORTED, Purchase.Status.PARTIAL):
        raise CostError("Only purchases that are in stock can be corrected; a draft is edited directly")
    if total is None or total < 0:
        raise CostError("Enter the purchase total")
    if not reason.strip():
        raise CostError("Say why the cost changes")
    batches = list(StockBatch.objects.filter(purchase_line__purchase=purchase, purchase_line__included=True)
                   .select_related("lot", "purchase_line").order_by("id"))
    if not batches:
        raise CostError("This purchase has no stock batches")
    waiting = list(purchase.lines.filter(included=True, stock_batch__isnull=True).order_by("id"))
    weights = [b.purchase_line.sell_price or b.lot.price for b in batches]
    for line in waiting:
        if line.sell_price is None:
            raise CostError(f"{line.item} {line.color} (not in stock yet): give it a selling price to spread by")
        weights.append(line.sell_price)
    if not any(weights):
        raise CostError("No selling prices to spread by")
    costs = allocate(total, weights, [b.quantity_received for b in batches] + [l.quantity for l in waiting])
    changed = sum(correct_batch_cost(b, c, reason=reason, user=user) for b, c in zip(batches, costs))
    for line, cost in zip(waiting, costs[len(batches):]):
        line.unit_cost = cost
        line.save(update_fields=["unit_cost", "updated_at"])
    purchase.invoice_total = total
    purchase.save(update_fields=["invoice_total", "updated_at"])
    return changed
