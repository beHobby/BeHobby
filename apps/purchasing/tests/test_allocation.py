from decimal import Decimal

import pytest

from apps.purchasing.allocation import allocate, reconcile


def test_allocation_by_price_is_proportional():
    costs = allocate(Decimal("100.00"), [Decimal("3"), Decimal("1")], [1, 1])
    assert costs == [Decimal("75.0000"), Decimal("25.0000")]


def test_line_totals_add_up_to_the_invoice_for_single_unit_lines():
    costs = allocate(Decimal("10.00"), [Decimal("1")] * 3, [1, 1, 1])
    assert sum(costs) == Decimal("10.0000")


def test_part_out_does_not_give_every_part_the_same_cost():
    # A EUR 400 part-out: a minifig sold at 12.00 and 500 small parts at 0.05.
    costs = allocate(Decimal("400.00"), [Decimal("12.00"), Decimal("0.05")], [1, 500])
    assert costs[0] > costs[1] * 100
    assert abs(reconcile(Decimal("400.00"), costs, [1, 500])) <= Decimal("0.05")


def test_zero_basis_is_refused():
    with pytest.raises(ValueError):
        allocate(Decimal("10"), [Decimal("0")], [1])
