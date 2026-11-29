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
