"""Posting a purchase: its lines become stock batches with their unit cost.

A purchase arrives in receipts (deliveries): each receipt goes in stock on its own, and the
purchase is Partly in stock until the last one is in. Lines not in stock change nothing in stock. Posting works out
the fair cost of every line (landed.py: price paid or a share of the invoice, plus extra costs, in EUR), then gives
each line a StockBatch in the lot
for that item + colour + condition + completeness: the existing active lot if there is
one (its price stays), else a new lot at the line's selling price. Sales then use the
batches oldest first (FIFO), each at its own cost.
"""


from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.inventory import rules, services
from apps.inventory.models import (
    InventorySettings,
    Location,
    Lot,
    LotLocation,
    StockBatch,
    StockMovement,
)

from .models import Purchase, PurchaseLine


class PostingError(ValueError):
    pass


def _existing_lot(line: PurchaseLine) -> Lot | None:
    return (Lot.objects.filter(item=line.item, color=line.color, condition=line.condition,
                               completeness=line.completeness, status=Lot.Status.ACTIVE,
                               for_part_out=line.for_part_out)
            .order_by("id").first())


def allocate_by_price(purchase: Purchase) -> None:
    """Spread the goods on the invoice again over the lines not in stock yet: their typed prices are dropped.
    Receipts already in stock keep their cost: only what is left of the invoice is spread (see landed.py)."""
    from .landed import apply_auto, compute

    if purchase.invoice_total is None:
        raise PostingError("Enter the invoice total first")
    waiting = purchase.lines.filter(included=True, stock_batch__isnull=True)
    if not waiting.exists():
        raise PostingError("Every line is in stock already")
    waiting.update(price_paid=None)
    plan = compute(purchase)
    if plan.problems:
        raise PostingError(" ".join(plan.problems))
    apply_auto(purchase)


def post_purchase(purchase: Purchase, user=None) -> list[Lot]:
    """Put every receipt not in stock yet in stock."""
    return post_receipt(purchase, None, user=user)


@transaction.atomic
def post_receipt(purchase: Purchase, receipt_no: int | None, user=None, line_ids=None) -> list[Lot]:
    """Put one receipt in stock (None: every receipt not in stock yet). With `line_ids`, only those lines
    (putting away line by line).

    Lines without a cost get their share of the invoice first (spread over all lines not in stock, so a later
    receipt keeps its share). With an invoice total, the costs may never add up to more than the invoice, and
    must match it once every line has a cost."""
    purchase = Purchase.objects.select_for_update().get(pk=purchase.pk)
    if not purchase.is_open:
        raise PostingError(f"Purchase #{purchase.number} is {purchase.get_status_display()}: nothing left to put in stock")
    waiting = purchase.lines.filter(included=True, stock_batch__isnull=True)
    scope = waiting if receipt_no is None else waiting.filter(receipt_no=receipt_no)
    if line_ids is not None:
        scope = scope.filter(pk__in=line_ids)
    lines = list(scope.select_related("item", "color"))
    if not lines:
        raise PostingError("Nothing to put in stock: no included lines waiting"
                           + (f" in receipt {receipt_no}" if receipt_no is not None else ""))
    from .landed import AUTO_REASON, apply, compute

    plan = compute(purchase)
    if plan.problems:
        raise PostingError(" ".join(plan.problems))
    costs = plan.by_line()
    missing = [l for l in lines if costs[l.pk].cost is None]
    if missing:
        names = ", ".join(f"{l.item.item_type}{l.item.number}" for l in missing)[:300]
        raise PostingError(f"No cost for: {names}. Fill in what you paid, or enter the goods total of the invoice.")
    apply(plan, reason=AUTO_REASON, user=user, freeze={l.pk for l in lines})
    lines = list(scope.select_related("item", "color"))

    now = timezone.now()
    reference = f"purchase:{purchase.number}"
    locations = {loc.code: loc for loc in Location.objects.all()}
    touched, new_lots = {}, []
    settings = InventorySettings.current()
    for line in lines:
        lot = _existing_lot(line)
        if lot is None:
            if line.sell_price is None and line.for_part_out:
                line.sell_price = Decimal(0)  # never for sale
            if line.sell_price is None:
                raise PostingError(f"{line.item} {line.color}: new in stock, so it needs a selling price")
            lot = Lot.objects.create(
                item=line.item, color=line.color, condition=line.condition, completeness=line.completeness,
                price=line.sell_price, comments=line.comments, managed_by=Lot.ManagedBy.OWN,
                is_listed=(settings.new_lots_listed if purchase.new_lots_listed is None else purchase.new_lots_listed)
                and not line.for_part_out, for_part_out=line.for_part_out,
                price_locked=rules.lock_for_comment(line.comments, settings),
            )
            new_lots.append(lot)
        batch = StockBatch.objects.create(
            lot=lot, purchase_line=line, received_at=now, quantity_received=line.quantity,
            quantity_remaining=line.quantity, unit_cost=line.unit_cost,
        )
        first_location = None
        wanted = rules.codes(line.location_code, settings)
        if not wanted and settings.suggest_old_location and not lot.locations.exists():
            wanted = rules.old_bins(line.item_id, line.color_id, line.condition, line.completeness, lot)
        if wanted and settings.location_strategy == InventorySettings.LocationStrategy.ONE:
            wanted = wanted[:1]
            if lot.locations.exclude(code=wanted[0]).exists():  # the lot moves to the new bin (logged as a move)
                services.set_locations(lot, wanted, user=user)
        for code in wanted:
            location = locations.get(code) or Location.objects.get_or_create(code=code)[0]
            locations[code] = location
            first_location = first_location or location
            LotLocation.objects.get_or_create(lot=lot, location=location,
                                              defaults={"is_primary": not lot.locations.exists()})
        StockMovement.objects.create(
            lot=lot, batch=batch, kind=StockMovement.Kind.RECEIPT, quantity=line.quantity,
            to_location=first_location, unit_cost=line.unit_cost, reference=reference, user=user,
        )
        touched[lot.pk] = lot

    done = not purchase.lines.filter(included=True, stock_batch__isnull=True).exists()
    purchase.status = Purchase.Status.POSTED if done else Purchase.Status.PARTIAL
    purchase.posted_at = purchase.posted_at or now
    purchase.save(update_fields=["status", "posted_at", "updated_at"])

    from apps.channels.outbox import (
        queue_lot,  # channels depend on purchasing, not the other way round
    )

    if new_lots and settings.new_lot_price == InventorySettings.NewLotPrice.FORMULA:
        from apps.inventory import repricing

        result = repricing.run(lots=Lot.objects.filter(pk__in=[lot.pk for lot in new_lots]))
        repricing.apply(result.changes)
        repricing.store(result.suggestions)
        for lot in new_lots:
            lot.refresh_from_db()

    for lot in touched.values():
        queue_lot(lot)
    return list(touched.values())


def stockroom_lots(purchase: Purchase, receipt_no: int):
    """Lots that got stock from this receipt and are still in the stockroom (held back from every channel)."""
    return Lot.objects.filter(batches__purchase_line__purchase=purchase, batches__purchase_line__receipt_no=receipt_no,
                              is_listed=False, for_part_out=False, status=Lot.Status.ACTIVE).distinct()


@transaction.atomic
def publish_receipt(purchase: Purchase, receipt_no: int) -> int:
    """Put the lots of a receipt that wait in the stockroom on sale. Returns how many lots."""
    from apps.channels.outbox import queue_lot

    lots = list(stockroom_lots(purchase, receipt_no))
    for lot in lots:
        lot.is_listed = True
        lot.save(update_fields=["is_listed", "updated_at"])
        queue_lot(lot)
    return len(lots)
