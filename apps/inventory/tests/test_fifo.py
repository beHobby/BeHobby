from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from apps.catalog.models import CatalogItem, Color
from apps.inventory.models import Location, Lot, StockBatch, StockMovement
from apps.inventory.services import InsufficientStock, consume_fifo, move_lot, return_to_batches

pytestmark = pytest.mark.django_db
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def lot():
    item = CatalogItem.objects.create(item_type="S", number="75367-1")
    color = Color.objects.create(id=0, name="(Not Applicable)")
    lot = Lot.objects.create(item=item, color=color, condition="N", price=Decimal("129.99"))
    for i, (qty, cost) in enumerate([(2, "90.00"), (3, "100.00"), (1, None)]):
        StockBatch.objects.create(
            lot=lot, received_at=T0 + timedelta(days=i), quantity_received=qty, quantity_remaining=qty,
            unit_cost=Decimal(cost) if cost else None,
        )
    return lot


def test_oldest_batch_is_sold_first(lot):
    taken = consume_fifo(lot, 3, reference="order:1")
    assert [(c.quantity, c.unit_cost) for c in taken] == [(2, Decimal("90.0000")), (1, Decimal("100.0000"))]
    assert lot.quantity == 3
    assert sum(StockMovement.objects.filter(kind="sale").values_list("quantity", flat=True)) == -3


def test_not_enough_stock_changes_nothing(lot):
    with pytest.raises(InsufficientStock):
        consume_fifo(lot, 7)
    assert lot.quantity == 6
    assert not StockMovement.objects.exists()


def test_cancel_puts_units_back_into_the_same_batches(lot):
    taken = consume_fifo(lot, 4)
    return_to_batches(lot, taken, reference="order:1")
    assert list(lot.batches.order_by("received_at").values_list("quantity_remaining", flat=True)) == [2, 3, 1]


def test_move_changes_location_but_keeps_batches_and_cost(lot):
    storage = Location.objects.create(code="STORAGE")
    shelf = Location.objects.create(code="X001-05")
    move_lot(lot, storage)
    before = list(lot.batches.values_list("id", "quantity_remaining", "unit_cost"))
    move_lot(lot, shelf, from_location=storage)
    assert list(lot.locations.values_list("code", flat=True)) == ["X001-05"]
    assert list(lot.batches.values_list("id", "quantity_remaining", "unit_cost")) == before
    assert StockMovement.objects.filter(kind="move").count() == 2
