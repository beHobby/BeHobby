from decimal import Decimal
from pathlib import Path

import pytest

from apps.bricqer.importer import ImportFormatError, import_export
from apps.inventory.models import Lot, StockBatch, StockMovement
from apps.purchasing.models import Purchase

FIXTURE = Path(__file__).parent / "fixtures" / "sample_export.csv"

pytestmark = pytest.mark.django_db


def test_import_totals_match_the_export():
    report = import_export(FIXTURE)

    assert report.rows == 6
    assert report.lots == 4
    assert report.batches == 6
    assert report.purchases == 4
    assert report.units_received == 37
    assert report.units_remaining == 33
    # price x remaining: 8*0.10 + 3*129.99 + 1*4.50 + 20*0.10 + 1*49.99
    assert report.value_at_price == Decimal("447.2600")
    # cost x remaining, row 1 has no cost: 2*95.50 + 99 + 1.25 + 20*0.03 + 60
    assert report.value_at_cost == Decimal("351.8500")
    assert report.rows_without_cost == 1
    assert report.set_batches_cost_above_price == 1  # 10352-1 cost 60 > price 49.99


def test_rows_with_same_definition_become_one_lot_with_several_batches():
    import_export(FIXTURE)
    lot = Lot.objects.get(bricqer_definition_no=2)
    assert lot.item.sku == "S75367-1"
    assert lot.variation_sku == "S75367-1N0"
    assert lot.quantity == 3
    assert list(lot.batches.values_list("unit_cost", flat=True)) == [Decimal("95.5000"), Decimal("99.0000")]


def test_locations_are_split_on_comma_and_plus_but_not_on_spaces():
    import_export(FIXTURE)
    assert sorted(Lot.objects.get(bricqer_definition_no=2).locations.values_list("code", flat=True)) == [
        "B0118", "KA009-02",
    ]
    assert sorted(Lot.objects.get(bricqer_definition_no=3).locations.values_list("code", flat=True)) == [
        "C0015", "KA009-01",
    ]
    assert list(Lot.objects.get(bricqer_definition_no=4).locations.values_list("code", flat=True)) == [
        "PART-OUT 40516"
    ]


def test_every_unit_in_stock_has_an_import_movement():
    import_export(FIXTURE)
    total = sum(StockMovement.objects.filter(kind="import").values_list("quantity", flat=True))
    assert total == sum(StockBatch.objects.values_list("quantity_remaining", flat=True)) == 33


def test_import_is_idempotent():
    import_export(FIXTURE)
    second = import_export(FIXTURE)
    assert second.rows_skipped_existing == 6
    assert second.batches == 0
    assert StockBatch.objects.count() == 6


def test_correction_purchases_are_flagged():
    report = import_export(FIXTURE, correction_purchases={13})
    assert sorted(report.correction_purchases) == [13, 204]
    assert Purchase.objects.get(number=204).is_correction


def test_a_file_that_is_not_a_bricqer_export_is_refused(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("a,b,c\n1,2,3\n")
    with pytest.raises(ImportFormatError):
        import_export(bad)


def _newer_export(tmp_path, drop_batch=(), changes=None):
    """The sample export with some rows changed: {batch item no: {column: value}}."""
    import csv
    rows = list(csv.DictReader(open(FIXTURE, encoding="utf-8-sig")))
    out = tmp_path / "newer.csv"
    with open(out, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        for r in rows:
            n = int(r["(BatchItem #)"])
            if n in drop_batch:
                continue
            r.update((changes or {}).get(n, {}))
            writer.writerow(r)
    return out


def test_refresh_updates_prices_quantities_bins_and_empties_sold_batches(tmp_path):
    import_export(FIXTURE)
    newer = _newer_export(tmp_path, drop_batch={1}, changes={  # rows of one lot share its price and bins
        2: {"Remaining quantity": "1", "Price": "139.9900", "Location": "C0001"},
        3: {"Price": "139.9900", "Location": "C0001"}})
    report = import_export(newer, refresh=True, force=True)

    sold = StockBatch.objects.get(purchase_line__bricqer_batch_item_no=1)
    assert sold.quantity_remaining == 0
    lot = Lot.objects.get(bricqer_definition_no=2)
    assert lot.price == Decimal("153.99")  # Bricqer 139.99 + its 10% per platform
    assert lot.quantity == 2  # batch 2 went from 2 to 1, batch 3 still 1
    assert list(lot.locations.values_list("code", flat=True)) == ["C0001"]
    assert (report.batches_emptied, report.batches_changed, report.units_change, report.prices_changed) == (1, 1, -9, 1)
    moves = StockMovement.objects.filter(reference="bricqer:refresh")
    assert sorted(moves.values_list("quantity", flat=True)) == [-8, -1]

    again = import_export(newer, refresh=True, force=True)  # same file again: nothing more to do
    assert (again.batches_emptied, again.batches_changed, again.prices_changed, again.lots_bins_changed) == (0, 0, 0, 0)


def test_refresh_leaves_lots_managed_by_besync_alone(tmp_path):
    import_export(FIXTURE)
    Lot.objects.filter(bricqer_definition_no=2).update(managed_by=Lot.ManagedBy.OWN)
    import_export(_newer_export(tmp_path, changes={2: {"Remaining quantity": "0", "Price": "1.0000"}}), refresh=True)
    lot = Lot.objects.get(bricqer_definition_no=2)
    assert (lot.price, lot.quantity) == (Decimal("142.99"), 3)  # 129.99 + 10% from the first import, untouched


def test_refresh_refuses_a_partial_file(tmp_path):
    import_export(FIXTURE)
    with pytest.raises(ImportFormatError, match="Use --force"):
        import_export(_newer_export(tmp_path, drop_batch={1, 4}), refresh=True)  # 2 of 6 batches


def test_refresh_follows_a_batch_that_grew_in_bricqer(tmp_path):
    import_export(FIXTURE)
    import_export(_newer_export(tmp_path, changes={4: {"Quantity": "5", "Remaining quantity": "5"}}), refresh=True)
    batch = StockBatch.objects.get(purchase_line__bricqer_batch_item_no=4)
    assert (batch.quantity_received, batch.quantity_remaining, batch.purchase_line.quantity) == (5, 5, 5)
