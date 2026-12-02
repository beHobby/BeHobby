"""No more 10% per platform (Yves, 2 Dec 2026): the lot price becomes the price the platforms show.

Every channel had an active "Markup on lot price" rule of +10% (rounded to the cent half-to-even,
like Bricqer). This folds that markup into every lot price once, logs each change in the price
history, and sets the rules to 0% (100% in Settings > Marketplace pricing), so the platforms keep
showing exactly the same prices.
Nothing happens on a database without such rules.
"""

from decimal import ROUND_HALF_EVEN, Decimal

from django.db import migrations

MARKUP = Decimal("10")


def fold(apps, schema_editor):
    PricingRule = apps.get_model("sales_channels", "PricingRule")
    Lot = apps.get_model("inventory", "Lot")
    LotPriceHistory = apps.get_model("inventory", "LotPriceHistory")
    rules = PricingRule.objects.filter(is_active=True, basis="lot_price", adjustment_pct=MARKUP, adjustment_abs=0)
    if not rules.exists():
        return
    factor = 1 + MARKUP / 100
    history = []
    for lot in Lot.objects.only("id", "price").iterator(chunk_size=2000):
        new = (lot.price * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        if new != lot.price:
            history.append(LotPriceHistory(lot_id=lot.id, old_price=lot.price, new_price=new,
                                           source="platform markup folded in"))
            Lot.objects.filter(pk=lot.pk).update(price=new)
    LotPriceHistory.objects.bulk_create(history, batch_size=2000)
    rules.update(adjustment_pct=0, name="Marketplace pricing")


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0003_lot_min_price"),
        ("sales_channels", "0003_remove_marketinfo_market_info_unique_and_more"),
    ]

    operations = [migrations.RunPython(fold, migrations.RunPython.noop)]
