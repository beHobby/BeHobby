"""Spread a purchase invoice over its lines, by selling price or by weight.

Line totals are split with the largest-remainder method so they add up to the invoice
total exactly at 4 decimals. Unit costs are then rounded to 4 decimals, so for lines
with several units the sum of unit_cost * quantity can differ from the invoice by at most
half a ten-thousandth per unit; reconcile() reports that difference.
"""

from decimal import ROUND_DOWN, Decimal

QUANT = Decimal("0.0001")


def allocate(total: Decimal, weights: list[Decimal], quantities: list[int]) -> list[Decimal]:
    """Return a unit cost per line so that sum(unit_cost * qty) == total.

    weights: the basis per unit (selling price per unit, or weight per unit).
    quantities: units per line.
    """
    if len(weights) != len(quantities):
        raise ValueError("weights and quantities must have the same length")
    total = Decimal(total)
    line_basis = [Decimal(w) * q for w, q in zip(weights, quantities)]
    basis_sum = sum(line_basis)
    if basis_sum <= 0:
        raise ValueError("cannot allocate: every line has zero price or weight")

    # Work in units of 0.0001 on line totals, then derive unit costs.
    total_units = int((total / QUANT).to_integral_value())
    exact = [b / basis_sum * total_units for b in line_basis]
    floored = [int(e.to_integral_value(rounding=ROUND_DOWN)) for e in exact]
    shortfall = total_units - sum(floored)
    order = sorted(range(len(exact)), key=lambda i: exact[i] - floored[i], reverse=True)
    for i in order[:shortfall]:
        floored[i] += 1

    unit_costs = []
    for units, qty in zip(floored, quantities):
        if qty == 0:
            unit_costs.append(Decimal("0"))
            continue
        unit_costs.append((Decimal(units) * QUANT / qty).quantize(QUANT))
    return unit_costs


def reconcile(total: Decimal, unit_costs: list[Decimal], quantities: list[int]) -> Decimal:
    """Difference between the invoice total and what the allocated unit costs add up to."""
    return Decimal(total) - sum(Decimal(c) * q for c, q in zip(unit_costs, quantities))
