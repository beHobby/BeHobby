from datetime import datetime, timezone
from decimal import Decimal

import pytest

from apps.catalog.models import CatalogItem, Color
from apps.channels.models import Channel
from apps.inventory.models import Lot, StockBatch
from apps.purchasing.models import Purchase, PurchaseLine


@pytest.fixture(autouse=True)
def no_live_feedback(monkeypatch):
    from apps.sales import feedback

    monkeypatch.setattr(feedback, "ONLINE", False)


@pytest.fixture(autouse=True)
def channel_env(monkeypatch):
    for k, v in {
        "CHANNEL_BRICKLINK_CONSUMER_KEY": "ck", "CHANNEL_BRICKLINK_CONSUMER_SECRET": "cs",
        "CHANNEL_BRICKLINK_TOKEN_VALUE": "tv", "CHANNEL_BRICKLINK_TOKEN_SECRET": "ts",
        "CHANNEL_BRICKOWL_API_KEY": "bokey",
        "CHANNEL_WOOCOMMERCE_CONSUMER_KEY": "wck", "CHANNEL_WOOCOMMERCE_CONSUMER_SECRET": "wcs",
    }.items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def bl_channel(db):
    return Channel.objects.create(name="BrickLink", kind=Channel.Kind.BRICKLINK, credentials_ref="BRICKLINK",
                                  daily_call_budget=4000)


@pytest.fixture
def stock(db):
    """Two lots: a used set (3 units over 2 batches) and a part (100 units)."""
    black = Color.objects.create(id=11, name="Black")
    none = Color.objects.create(id=0, name="(Not Applicable)")
    s = CatalogItem.objects.create(item_type="S", number="75367-1", name="Venator")
    p = CatalogItem.objects.create(item_type="P", number="3001", name="Brick 2 x 4")
    purchase = Purchase.objects.create(number=1, status=Purchase.Status.POSTED)
    set_lot = Lot.objects.create(item=s, color=none, condition="U", completeness="C", price=Decimal("499.99"),
                                 managed_by=Lot.ManagedBy.OWN)
    part_lot = Lot.objects.create(item=p, color=black, condition="U", price=Decimal("0.0500"),
                                  managed_by=Lot.ManagedBy.OWN)
    for i, (lot, qty, cost) in enumerate([(set_lot, 1, "300"), (set_lot, 2, "320"), (part_lot, 100, "0.02")]):
        line = PurchaseLine.objects.create(purchase=purchase, item=lot.item, color=lot.color,
                                           condition=lot.condition, completeness=lot.completeness, quantity=qty,
                                           unit_cost=Decimal(cost))
        StockBatch.objects.create(lot=lot, purchase_line=line, quantity_received=qty, quantity_remaining=qty,
                                  unit_cost=Decimal(cost), received_at=datetime(2025, 1, 1 + i, tzinfo=timezone.utc))
    return {"set": set_lot, "part": part_lot}
