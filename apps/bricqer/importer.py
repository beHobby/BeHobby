"""Import Bricqer's unconsolidated inventory export (CSV) as opening stock.

Mapping (one CSV row = one Bricqer "batch item"):
    (Definition #)  -> Lot               (item + colour + condition + completeness + price)
    (BatchItem #)   -> PurchaseLine + StockBatch (units from one purchase, with unit cost)
    Purchase #      -> Purchase          (status "imported")
    Batch #         -> PurchaseLine.receipt_no
    Location        -> Location(s), split on "," and " + "

The export has no dates. Until real purchase dates are read from the Bricqer API, FIFO
order follows Bricqer's batch item number, which grows as stock was added.

The import is idempotent: rows already imported (same BatchItem #) are skipped.
"""

import csv
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from apps.catalog.models import CatalogItem, Color, ItemType
from apps.inventory.models import Location, Lot, LotLocation, StockBatch, StockMovement
from apps.purchasing.models import Completeness, Purchase, PurchaseLine, Supplier, SupplierAlias

EXPECTED_COLUMNS = [
    "Purchase #", "Purchase description", "Purchase contact", "Batch #", "Item Type", "Item ID",
    "Color", "Color ID", "Condition", "Quantity", "Remaining quantity", "Price", "Purchase price",
    "Comments", "Completeness", "Location", "(BatchItem #)", "(Definition #)",
]

# FIFO placeholder: batch item n is treated as received n seconds after this moment.
FIFO_BASE = datetime(2024, 1, 1, tzinfo=timezone.get_fixed_timezone(0))

CORRECTION_PATTERN = re.compile(r"\b(by error|correction|corrected|re-?add(ed)?)\b", re.IGNORECASE)
LOCATION_SPLIT = re.compile(r"\s*(?:,|\s\+\s)\s*")


class ImportFormatError(Exception):
    pass


@dataclass
class ImportReport:
    rows: int = 0
    rows_skipped_existing: int = 0
    lots: int = 0
    batches: int = 0
    purchases: int = 0
    units_received: int = 0
    units_remaining: int = 0
    value_at_price: Decimal = Decimal("0")
    value_at_cost: Decimal = Decimal("0")
    rows_without_cost: int = 0
    units_remaining_by_type: Counter = field(default_factory=Counter)
    value_at_price_by_type: dict = field(default_factory=dict)
    set_batches_cost_above_price: int = 0
    correction_purchases: list = field(default_factory=list)

    def as_lines(self) -> list[str]:
        lines = [
            f"Rows read:                 {self.rows:,}",
            f"Rows already imported:     {self.rows_skipped_existing:,}",
            f"Lots:                      {self.lots:,}",
            f"Stock batches:             {self.batches:,}",
            f"Purchases:                 {self.purchases:,}",
            f"Units received:            {self.units_received:,}",
            f"Units in stock:            {self.units_remaining:,}",
            f"Stock value at price:      EUR {self.value_at_price:,.2f}",
            f"Stock value at cost:       EUR {self.value_at_cost:,.2f}",
            f"Batches without cost:      {self.rows_without_cost:,}",
            f"Set batches cost > price:  {self.set_batches_cost_above_price:,}",
            "Units in stock by type:    "
            + ", ".join(f"{t} {n:,}" for t, n in sorted(self.units_remaining_by_type.items())),
        ]
        if self.correction_purchases:
            lines.append(
                "Purchases flagged as corrections (review): "
                + ", ".join(f"#{n}" for n in sorted(self.correction_purchases))
            )
        return lines


def _decimal(value: str) -> Decimal | None:
    value = (value or "").strip()
    if not value:
        return None
    return Decimal(value)


def _split_locations(raw: str) -> list[str]:
    return [code for code in LOCATION_SPLIT.split((raw or "").strip()) if code]


def read_rows(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in EXPECTED_COLUMNS if c not in (reader.fieldnames or [])]
        if missing:
            raise ImportFormatError(f"Not a Bricqer unconsolidated export, missing columns: {missing}")
        return list(reader)


@transaction.atomic
def import_export(path: Path, *, correction_purchases: set[int] | None = None) -> ImportReport:
    rows = read_rows(Path(path))
    report = ImportReport(rows=len(rows))
    correction_purchases = set(correction_purchases or ())

    colors = {c.pk: c for c in Color.objects.all()}
    items: dict[tuple[str, str], CatalogItem] = {
        (i.item_type, i.number): i for i in CatalogItem.objects.all()
    }
    locations = {loc.code: loc for loc in Location.objects.all()}
    suppliers: dict[str, Supplier] = {}
    purchases = {p.bricqer_purchase_no: p for p in Purchase.objects.exclude(bricqer_purchase_no=None)}
    lots = {lot.bricqer_definition_no: lot for lot in Lot.objects.exclude(bricqer_definition_no=None)}
    existing_lines = set(
        PurchaseLine.objects.exclude(bricqer_batch_item_no=None).values_list("bricqer_batch_item_no", flat=True)
    )
    lot_locations = set(LotLocation.objects.values_list("lot_id", "location_id"))

    def supplier_for(name: str) -> Supplier | None:
        name = (name or "").strip()
        if not name:
            return None
        if name not in suppliers:
            alias = SupplierAlias.objects.select_related("supplier").filter(alias=name).first()
            suppliers[name] = alias.supplier if alias else Supplier.objects.get_or_create(name=name)[0]
        return suppliers[name]

    for row in rows:
        batch_item_no = int(row["(BatchItem #)"])
        if batch_item_no in existing_lines:
            report.rows_skipped_existing += 1
            continue

        item_type = ItemType.from_label(row["Item Type"])
        number = row["Item ID"].strip()
        key = (item_type.value, number)
        item = items.get(key)
        if item is None:
            item = CatalogItem.objects.create(
                item_type=item_type, number=number, source=CatalogItem.Source.IMPORT
            )
            items[key] = item

        color_id = int(row["Color ID"] or 0)
        color = colors.get(color_id)
        if color is None:
            name = row["Color"].strip() or "(Not Applicable)"
            color = Color.objects.create(id=color_id, name=name)
            colors[color_id] = color

        purchase_no = int(row["Purchase #"])
        purchase = purchases.get(purchase_no)
        if purchase is None:
            description = row["Purchase description"].strip()
            is_correction = purchase_no in correction_purchases or bool(CORRECTION_PATTERN.search(description))
            purchase = Purchase.objects.create(
                number=purchase_no,
                bricqer_purchase_no=purchase_no,
                description=description[:300],
                supplier=supplier_for(row["Purchase contact"]),
                status=Purchase.Status.IMPORTED,
                is_correction=is_correction,
            )
            purchases[purchase_no] = purchase
            report.purchases += 1
            if is_correction:
                report.correction_purchases.append(purchase_no)

        price = _decimal(row["Price"]) or Decimal("0")
        definition_no = int(row["(Definition #)"])
        lot = lots.get(definition_no)
        completeness = row["Completeness"].strip()
        if completeness not in Completeness.values:
            raise ImportFormatError(f"Unknown completeness {completeness!r} on batch item {batch_item_no}")
        if lot is None:
            lot = Lot.objects.create(
                item=item,
                color=color,
                condition=row["Condition"].strip(),
                completeness=completeness,
                price=price,
                comments=row["Comments"].strip()[:500],
                managed_by=Lot.ManagedBy.BRICQER,
                bricqer_definition_no=definition_no,
            )
            lots[definition_no] = lot
            report.lots += 1

        for code in _split_locations(row["Location"]):
            location = locations.get(code)
            if location is None:
                location = Location.objects.create(code=code)
                locations[code] = location
            if (lot.pk, location.pk) not in lot_locations:
                LotLocation.objects.create(lot=lot, location=location)
                lot_locations.add((lot.pk, location.pk))

        quantity = int(row["Quantity"])
        remaining = int(row["Remaining quantity"])
        unit_cost = _decimal(row["Purchase price"])
        line = PurchaseLine.objects.create(
            purchase=purchase,
            receipt_no=int(row["Batch #"] or 1),
            item=item,
            color=color,
            condition=row["Condition"].strip(),
            completeness=completeness,
            quantity=quantity,
            unit_cost=unit_cost,
            bricqer_batch_item_no=batch_item_no,
        )
        batch = StockBatch.objects.create(
            lot=lot,
            purchase_line=line,
            received_at=FIFO_BASE + timedelta(seconds=batch_item_no),
            quantity_received=quantity,
            quantity_remaining=remaining,
            unit_cost=unit_cost,
        )
        if remaining:
            StockMovement.objects.create(
                lot=lot, batch=batch, kind=StockMovement.Kind.IMPORT, quantity=remaining,
                unit_cost=unit_cost, reference=f"bricqer:batchitem:{batch_item_no}",
            )
        existing_lines.add(batch_item_no)

        report.batches += 1
        report.units_received += quantity
        report.units_remaining += remaining
        report.units_remaining_by_type[item_type.label] += remaining
        report.value_at_price += price * remaining
        if unit_cost is None:
            report.rows_without_cost += 1
        else:
            report.value_at_cost += unit_cost * remaining
            if item_type == ItemType.SET and unit_cost > price:
                report.set_batches_cost_above_price += 1

    return report
