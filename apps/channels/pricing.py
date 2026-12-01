"""What price a channel should show for a lot.

For now this applies the channel's first active "lot price" rule: a markup in % (Bricqer
adds 10% on BrickLink and behobby.com) plus rounding. Market-based rules (BL Metrics
style) come later and will plug in here.
"""

from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, Decimal

from .models import Channel, PricingRule

# name -> (step, how). Bricqer rounds the markup to the cent "half to even" (banker's rounding):
# 0.165 -> 0.16 and 0.175 -> 0.18, every other value to the nearest cent: "cent_even".
ROUNDING = {
    "none": (Decimal("0.0001"), ROUND_HALF_UP),
    "3dp": (Decimal("0.001"), ROUND_HALF_UP),
    "3dp_down": (Decimal("0.001"), ROUND_DOWN),
    "cent": (Decimal("0.01"), ROUND_HALF_UP),
    "cent_down": (Decimal("0.01"), ROUND_DOWN),
    "cent_even": (Decimal("0.01"), ROUND_HALF_EVEN),
}


def channel_rule(channel: Channel) -> PricingRule | None:
    return channel.pricing_rules.filter(is_active=True, basis=PricingRule.Basis.LOT_PRICE).order_by("position").first()


def channel_price(base: Decimal, channel: Channel, rule: PricingRule | None = None) -> Decimal:
    rule = rule if rule is not None else channel_rule(channel)
    if rule is None:
        return Decimal(base)
    price = Decimal(base) * (1 + rule.adjustment_pct / 100) + rule.adjustment_abs
    step, how = ROUNDING.get(rule.rounding, ROUNDING["none"])
    price = price.quantize(step, rounding=how)
    if rule.min_price is not None:
        price = max(price, rule.min_price)
    if rule.max_price is not None:
        price = min(price, rule.max_price)
    return price


def rounding_tie_alternative(base: Decimal, channel: Channel, rule: PricingRule | None = None) -> Decimal | None:
    """When the marked-up price lies exactly halfway between two steps, the other way of rounding it.

    Bricqer doesn't round these ties consistently (36.35 + 10% = 39.985 shows as 39.99, while
    0.15 + 10% = 0.165 shows as 0.16), so a platform price either way is right.
    """
    rule = rule if rule is not None else channel_rule(channel)
    if rule is None:
        return None
    raw = Decimal(base) * (1 + rule.adjustment_pct / 100) + rule.adjustment_abs
    step, _how = ROUNDING.get(rule.rounding, ROUNDING["none"])
    if (raw / step) % 1 != Decimal("0.5"):
        return None
    down, up = raw.quantize(step, rounding=ROUND_DOWN), raw.quantize(step, rounding=ROUND_UP)
    return up if channel_price(base, channel, rule) == down else down
