"""What each Claude API call costs, logged per shop (AiUsage) so it can be charged on later.

Prices are Anthropic's list prices in USD per million tokens, edited in the admin (Core › AI prices); PRICES below
seeds that table (checked 4 Dec 2026) and is used while it is empty. The server-side fallback can
answer with another model, so the price is looked up by the model that actually answered. A model not in the
table is priced as Claude Opus 5.5 and the note says so."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

M = Decimal(1_000_000)
# model prefix: (input, output, cache read) in USD per million tokens. Cache writes (5 min) = 1.25 x input.
PRICES = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20"), Decimal("0.20")),
    "claude-opus-5": (Decimal("5"), Decimal("25"), Decimal("0.50")),
    "claude-opus-4-8": (Decimal("5"), Decimal("25"), Decimal("0.50")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10"), Decimal("0.10")),
    "claude-sonnet-5": (Decimal("2"), Decimal("10"), Decimal("0.20")),
    "claude-fable-5-2": (Decimal("8"), Decimal("40"), Decimal("0.20")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50"), Decimal("0.01")),
}
DEFAULT = "claude-opus-5-5"


def _table() -> tuple[dict, str]:
    """The prices from the admin (AI prices), else the built-in list."""
    from apps.core.models import AiPrice

    rows = list(AiPrice.objects.all())
    if not rows:
        return {k: v + (None, None, None) for k, v in PRICES.items()}, DEFAULT
    default = next((r.model for r in rows if r.is_default), DEFAULT)
    table = {r.model: (r.input_per_m, r.output_per_m, r.cache_read_per_m, r.cache_write_per_m, r.sell_input_per_m,
                       r.sell_output_per_m) for r in rows}
    if default not in table:
        table[default] = PRICES.get(default, PRICES[DEFAULT]) + (None, None, None)
    return table, default


def price_of(model: str) -> tuple[tuple, bool]:
    """((input, output, cache read, cache write or None, shop input, shop output), known). Longest matching prefix wins, so
    claude-opus-5-5 is not priced as claude-opus-5."""
    table, default = _table()
    for key in sorted(table, key=len, reverse=True):
        if model == key or model.startswith(key + "-") or model.startswith(key + "@"):
            return table[key], True
    return table[default], False


def cost_usd(model: str, inp: int, out: int, cache_read: int = 0, cache_write: int = 0) -> tuple[Decimal, bool]:
    (pin, pout, pread, pwrite, _, _), known = price_of(model)
    pwrite = pin * Decimal("1.25") if pwrite is None else pwrite
    cost = (inp * pin + out * pout + cache_read * pread + cache_write * pwrite) / M
    return cost.quantize(Decimal("0.000001")), known


def charge_eur(model: str, inp: int, out: int, cache_read: int = 0, cache_write: int = 0) -> Decimal | None:
    """What the shop pays in EUR excl. VAT, at the selling prices in AI prices; None when no selling price is set."""
    (_, _, _, _, sin, sout), _ = price_of(model)
    if sin is None and sout is None:
        return None
    total = (inp + cache_read + cache_write) * (sin or 0) + out * (sout or 0)
    return (total / M).quantize(Decimal("0.000001"))


def record(response, *, feature: str, shop=None, user=None, note: str = "", ok: bool = True):
    """Log one API response. Never raises: a logging problem must not break the read itself."""
    from apps.core.fx import rate_on
    from apps.core.models import AiUsage, ShopProfile

    try:
        usage = getattr(response, "usage", None)
        inp = getattr(usage, "input_tokens", 0) or 0
        out = getattr(usage, "output_tokens", 0) or 0
        cread = getattr(usage, "cache_read_input_tokens", 0) or 0
        cwrite = getattr(usage, "cache_creation_input_tokens", 0) or 0
        model = str(getattr(response, "model", "") or "")
        usd, known = cost_usd(model, inp, out, cread, cwrite)
        rate = rate_on("USD", date.today())
        if not known:
            note = (note + " · price estimated (unknown model)").strip(" ·")
        if shop is None:
            shop = ShopProfile.current()
        return AiUsage.objects.create(
            shop=shop, user=user if getattr(user, "is_authenticated", False) else None, feature=feature,
            model=model[:60], input_tokens=inp, output_tokens=out, cache_read_tokens=cread,
            cache_write_tokens=cwrite, cost_usd=usd, cost_eur=(usd * rate).quantize(Decimal("0.000001")) if rate else None,
            charge_eur=charge_eur(model, inp, out, cread, cwrite), ok=ok, note=note[:300], request_id=str(getattr(response, "_request_id", "") or "")[:100],
        )
    except Exception:  # noqa: BLE001 - logging must never break the feature
        import logging

        logging.getLogger(__name__).exception("Could not log AI usage")
        return None


def month_start(day: date) -> date:
    return day.replace(day=1)


def summary(shop=None, months: int = 2) -> list[dict]:
    """This month and the months before: reads, tokens and cost, newest first."""
    from apps.core.models import AiUsage

    today = timezone.localdate()
    starts = []
    start = month_start(today)
    for _ in range(months):
        starts.append(start)
        start = month_start(start - timedelta(days=1))
    rows = []
    for i, start in enumerate(starts):
        end = starts[i - 1] if i else None
        qs = AiUsage.objects.filter(at__date__gte=start)
        if end:
            qs = qs.filter(at__date__lt=end)
        if shop is not None:
            qs = qs.filter(shop=shop)
        agg = qs.aggregate(
            reads=Count("id"), failed=Count("id", filter=Q(ok=False)),
            tokens_in=Coalesce(Sum("input_tokens"), 0), tokens_out=Coalesce(Sum("output_tokens"), 0),
            usd=Coalesce(Sum("cost_usd"), Decimal(0)), eur=Sum("cost_eur"), charge=Sum("charge_eur"),
            eur_missing=Count("id", filter=Q(cost_eur__isnull=True)),
        )
        agg["month"] = start
        agg["avg_usd"] = (agg["usd"] / agg["reads"]).quantize(Decimal("0.0001")) if agg["reads"] else None
        agg["avg_charge"] = (agg["charge"] / agg["reads"]).quantize(Decimal("0.0001")) \
            if agg["reads"] and agg["charge"] is not None else None
        rows.append(agg)
    return rows

