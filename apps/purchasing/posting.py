"""Posting a purchase: its lines become stock batches with their unit cost.

A draft purchase changes nothing in stock. Posting checks that every line has a cost (or
spreads the invoice total by selling price), then gives each line a StockBatch in the lot
for that item + colour + condition + completeness: the existing active lot if there is
one (its price stays), else a new lot at the line's selling price. Sales then use the
batches oldest first (FIFO), each at its own cost.
"""

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.bricqer.importer import _split_locations
from apps.inventory.models import Location, Lot, LotLocation, StockBatch, StockMovement

from .allocation import allocate, reconcile
from .models import Purchase, PurchaseLine


class PostingError(ValueError):
    pass


def _existing_lot(line: PurchaseLine) -> Lot | None:
    return (Lot.objects.filter(item=line.item, color=line.color, condition=line.condition,
                               completeness=line.completeness, status=Lot.Status.ACTIVE)
            .order_by("id").first())


def allocate_by_price(purchase: Purchase) -> None:
    """Spread the invoice total over the included lines in proportion to selling price."""
    if purchase.invoice_total is None:
        raise PostingError("Enter the invoice total first")
    lines = list(purchase.lines.filter(included=True).select_related("item", "color"))
    weights = []
    for line in lines:
        price = line.sell_price
        if price is None:
            lot = _existing_lot(line)
            price = lot.price if lot else None
        if price is None:
            raise PostingError(f"{line.item} {line.color}: no selling price to spread the invoice by")
        weights.append(price)
    costs = allocate(purchase.invoice_total, weights, [l.quantity for l in lines])
    for line, cost in zip(lines, costs):
        line.unit_cost = cost
        line.save(update_fields=["unit_cost", "updated_at"])


@transaction.atomic
def post_purchase(purchase: Purchase, user=None) -> list[Lot]:
    purchase = Purchase.objects.select_for_update().get(pk=purchase.pk)
    if purchase.status != Purchase.Status.DRAFT:
        raise PostingError(f"Purchase #{purchase.number} is {purchase.get_status_display()}, only drafts can be posted")
    lines = list(purchase.lines.filter(included=True).select_related("item", "color"))
    if not lines:
        raise PostingError("The purchase has no lines")
    if any(l.unit_cost is None for l in lines):
        if purchase.invoice_total is None:
            missing = ", ".join(f"{l.item.item_type}{l.item.number}" for l in lines if l.unit_cost is None)[:300]
            raise PostingError(f"No cost for: {missing}. Fill in the costs, or enter the invoice total.")
        allocate_by_price(purchase)
        lines = list(purchase.lines.filter(included=True).select_related("item", "color"))
    if purchase.invoice_total is not None:
        units = sum(l.quantity for l in lines)
        diff = reconcile(purchase.invoice_total, [l.unit_cost for l in lines], [l.quantity for l in lines])
        if abs(diff) > Decimal("0.01") + Decimal("0.00005") * units:
            raise PostingError(f"The lines add up to {purchase.invoice_total - diff:.2f}, "
                               f"the invoice says {purchase.invoice_total:.2f}")

    now = timezone.now()
    reference = f"purchase:{purchase.number}"
    locations = {loc.code: loc for loc in Location.objects.all()}
    touched = {}
    for line in lines:
        lot = _existing_lot(line)
        if lot is None:
            if line.sell_price is None:
                raise PostingError(f"{line.item} {line.color}: new in stock, so it needs a selling price")
            lot = Lot.objects.create(
                item=line.item, color=line.color, condition=line.condition, completeness=line.completeness,
                price=line.sell_price, comments=line.comments, managed_by=Lot.ManagedBy.OWN,
            )
        batch = StockBatch.objects.create(
            lot=lot, purchase_line=line, received_at=now, quantity_received=line.quantity,
            quantity_remaining=line.quantity, unit_cost=line.unit_cost,
        )
        first_location = None
        for code in _split_locations(line.location_code):
            location = locations.get(code) or Location.objects.create(code=code)
            locations[code] = location
            first_location = first_location or location
            LotLocation.objects.get_or_create(lot=lot, location=location,
                                              defaults={"is_primary": not lot.locations.exists()})
        StockMovement.objects.create(
            lot=lot, batch=batch, kind=StockMovement.Kind.RECEIPT, quantity=line.quantity,
            to_location=first_location, unit_cost=line.unit_cost, reference=reference, user=user,
        )
        touched[lot.pk] = lot

    purchase.status, purchase.posted_at = Purchase.Status.POSTED, now
    purchase.save(update_fields=["status", "posted_at", "updated_at"])

    from apps.channels.outbox import queue_lot  # channels depend on purchasing, not the other way round

    for lot in touched.values():
        queue_lot(lot)
    return list(touched.values())
