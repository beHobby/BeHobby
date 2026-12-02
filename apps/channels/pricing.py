"""What price a channel should show for a lot.

The lot price is the price the buyer sees on every platform (Yves, 2 Dec 2026: no more 10% added per
platform). A channel can still have an active "lot price" rule (a markup in % plus rounding); by default
there is none. Market-based rules (BL Metrics style) come later and will plug in here.

Bricqer still adds its 10% until the switch-over, so its exported "Price" is converted on import
(from_bricqer) into the price the platforms show.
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


BRICQER_MARKUP = Decimal("10")  # what Bricqer adds on BrickLink, BrickOwl and behobby.com


def from_bricqer(base: Decimal) -> Decimal:
    """Bricqer's base price -> the price on the platforms: + 10%, to the cent half-to-even like Bricqer."""
    return (Decimal(base) * (1 + BRICQER_MARKUP / 100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def bricqer_tie_alternative(price: Decimal) -> Decimal | None:
    """If a Bricqer price + 10% landed exactly between two cents, the other way of rounding it.

    Bricqer rounds those ties either way (see rounding_tie_alternative), so the shadow compare accepts both."""
    price = Decimal(price)
    for cents in range(-2, 3):
        base = (price / (1 + BRICQER_MARKUP / 100)).quantize(Decimal("0.01")) + Decimal(cents) / 100
        raw = base * (1 + BRICQER_MARKUP / 100)
        if (raw / Decimal("0.01")) % 1 != Decimal("0.5"):
            continue
        down, up = raw.quantize(Decimal("0.01"), rounding=ROUND_DOWN), raw.quantize(Decimal("0.01"), rounding=ROUND_UP)
        if price == down:
            return up
        if price == up:
            return down
    return None


def percentages() -> list[tuple[Channel, Decimal]]:
    """Settings > Marketplace pricing, like Bricqer: each channel's price as a % of the lot price (100 = same)."""
    out = []
    for channel in Channel.objects.order_by("name"):
        rule = channel_rule(channel)
        out.append((channel, 100 + (rule.adjustment_pct if rule else Decimal(0))))
    return out


def set_percentages(wanted: dict[int, str]) -> list[str]:
    """Save the % per channel id; the listings of BeSync-managed lots on a changed channel get the new price.

    Returns '<channel> 105%' for each change. Raises ValueError for a % that is not a number from 50 to 300."""
    from .outbox import queue_lot
    from apps.inventory.models import Lot

    parsed = {}
    for channel_id, text in wanted.items():
        try:
            pct = Decimal(str(text).replace(",", ".").replace("%", "").strip())
        except Exception:
            raise ValueError(f"Not a percentage: {text!r}")
        if not Decimal(50) <= pct <= Decimal(300):
            raise ValueError("A marketplace percentage must be between 50% and 300%.")
        parsed[channel_id] = pct.quantize(Decimal("0.01"))
    changed = []
    for channel in Channel.objects.filter(pk__in=parsed):
        rule = channel_rule(channel)
        old = 100 + (rule.adjustment_pct if rule else Decimal(0))
        if parsed[channel.pk] == old:
            continue
        if rule is None:
            rule = PricingRule(channel=channel, name="Marketplace pricing", basis=PricingRule.Basis.LOT_PRICE,
                               rounding="cent_even")
        rule.adjustment_pct = parsed[channel.pk] - 100
        rule.save()
        for lot in Lot.objects.filter(managed_by=Lot.ManagedBy.OWN, listings__channel=channel).distinct():
            queue_lot(lot, channels=[channel])
        changed.append(f"{channel.name} {parsed[channel.pk].normalize():f}%")
    return changed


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
