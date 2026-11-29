"""Stock operations. All quantity changes go through here so the ledger stays complete."""

from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction

from .models import Location, Lot, LotLocation, StockBatch, StockMovement


class InsufficientStock(Exception):
    pass


@dataclass
class Consumption:
    batch: StockBatch
    quantity: int
    unit_cost: Decimal | None


@transaction.atomic
def consume_fifo(lot: Lot, quantity: int, *, kind=StockMovement.Kind.SALE, reference="", user=None) -> list[Consumption]:
    """Take `quantity` units from the lot's oldest batches first.

    Returns which batches were used and at what cost, so the caller can record
    OrderLineCost rows. Raises InsufficientStock without changing anything if the lot
    does not hold enough units.
    """
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    batches = list(
        StockBatch.objects.select_for_update()
        .filter(lot=lot, quantity_remaining__gt=0)
        .order_by("received_at", "id")
    )
    available = sum(b.quantity_remaining for b in batches)
    if available < quantity:
        raise InsufficientStock(f"{lot}: {quantity} requested, {available} available")

    taken: list[Consumption] = []
    remaining = quantity
    for batch in batches:
        if remaining == 0:
            break
        take = min(batch.quantity_remaining, remaining)
        batch.quantity_remaining -= take
        batch.save(update_fields=["quantity_remaining", "updated_at"])
        StockMovement.objects.create(
            lot=lot, batch=batch, kind=kind, quantity=-take, unit_cost=batch.unit_cost,
            reference=reference, user=user,
        )
        taken.append(Consumption(batch=batch, quantity=take, unit_cost=batch.unit_cost))
        remaining -= take
    return taken


@transaction.atomic
def return_to_batches(lot: Lot, consumptions: list[Consumption], *, reference="", user=None):
    """Put units back into the exact batches they came from (order cancelled)."""
    for c in consumptions:
        batch = StockBatch.objects.select_for_update().get(pk=c.batch.pk)
        batch.quantity_remaining += c.quantity
        batch.save(update_fields=["quantity_remaining", "updated_at"])
        StockMovement.objects.create(
            lot=lot, batch=batch, kind=StockMovement.Kind.CANCEL, quantity=c.quantity,
            unit_cost=batch.unit_cost, reference=reference, user=user,
        )


@transaction.atomic
def move_lot(lot: Lot, to_location: Location, *, from_location: Location | None = None, user=None, reason=""):
    """Change where a lot is stored. Quantity, batches and costs stay exactly as they are."""
    if from_location is not None:
        LotLocation.objects.filter(lot=lot, location=from_location).delete()
    LotLocation.objects.get_or_create(lot=lot, location=to_location)
    StockMovement.objects.create(
        lot=lot, kind=StockMovement.Kind.MOVE, quantity=0,
        from_location=from_location, to_location=to_location, user=user, reason=reason,
    )
