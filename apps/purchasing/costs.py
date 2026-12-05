"""Correcting costs after stock is in: one batch, or a whole purchase spread again.

Every change is a CostAdjustment row (old cost, new cost, reason, who). The purchase line follows
the batch, and units already sold from that batch get the corrected cost too, so past margins are
right as well. Quantities never change here.
"""

from decimal import Decimal

from django.db import transaction

from apps.inventory.models import CostAdjustment, StockBatch

from .models import Purchase, PurchaseLine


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
    if batch.purchase_line_id:  # the line follows: its cost, and what was paid without the extra costs
        from .landed import exchange_rate

        line = PurchaseLine.objects.select_related("purchase").get(pk=batch.purchase_line_id)
        rate = exchange_rate(line.purchase)[0] or Decimal(1)
        paid = max((new_cost - line.extra_cost) / rate, Decimal(0)).quantize(Decimal("0.0001"))
        PurchaseLine.objects.filter(pk=line.pk).update(unit_cost=new_cost, price_paid=paid)
    from apps.sales.models import OrderLineCost  # sales depends on inventory, not the other way round

    OrderLineCost.objects.filter(batch=batch).update(unit_cost=new_cost)
    # Pieces moved to another lot (sets put aside to part out, or back) are the same pieces: same cost
    for moved in StockBatch.objects.filter(moved_from=batch).exclude(unit_cost=new_cost):
        correct_batch_cost(moved, new_cost, reason=f"Follows batch {batch.pk}: {reason.strip()}"[:300], user=user)
    return True


def moved_out(batch: StockBatch) -> int:
    """Pieces of this batch now in another lot (moved, not sold)."""
    from django.db.models import Sum

    return StockBatch.objects.filter(moved_from=batch).aggregate(n=Sum("quantity_received"))["n"] or 0


@transaction.atomic
def respread_purchase(purchase: Purchase, total: Decimal, *, reason: str, user=None) -> int:
    """Spread `total` (goods, purchase currency excl. VAT) again over every line of a purchase, by its key
    (selling price unless chosen otherwise): typed prices are dropped, the batches in stock change (each change
    logged) and, on a purchase partly in stock, the lines still waiting too. Extra costs come on top as always.

    Fixes Bricqer's 'every part of a part-out costs the same': a 2 x 4 brick and a printed tile
    now carry cost in proportion to what they sell for. Returns how many batches changed.
    """
    from .landed import apply, compute

    if purchase.status not in (Purchase.Status.POSTED, Purchase.Status.IMPORTED, Purchase.Status.PARTIAL):
        raise CostError("Only purchases that are in stock can be corrected; a draft is edited directly")
    if total is None or total < 0:
        raise CostError("Enter the purchase total")
    if not reason.strip():
        raise CostError("Say why the cost changes")
    if not StockBatch.objects.filter(purchase_line__purchase=purchase).exists():
        raise CostError("This purchase has no stock batches")
    purchase.invoice_total = total
    purchase.save(update_fields=["invoice_total", "updated_at"])
    purchase.lines.filter(included=True).update(price_paid=None)
    plan = compute(purchase)
    if plan.problems:
        raise CostError(" ".join(plan.problems))
    return apply(plan, reason=reason, user=user)
