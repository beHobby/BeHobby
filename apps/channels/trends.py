"""Trends per marketplace (Yves 3 Dec): home page answer time, API calls per day and the nightly marketplace
check, over a month, a quarter or a year, compared with the period before.

Everything is counted in the database from rows BeSync already keeps (SiteCheck, ApiCall, JobRun), so nothing
extra is stored. A year is shown per week to stay readable."""

from datetime import datetime, time as dtime, timedelta

from django.db.models import Avg, Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.core.models import JobRun

from .models import ApiCall, Channel, SiteCheck
from .sitecheck import PERIODS

CHECK_KINDS = {  # shadow_compare counts that are real differences, in short words
    "quantity_differences": "quantity", "reserved_differences": "open order", "price_differences": "price",
    "only_on_platform": "only on marketplace", "only_in_our_stock": "only in BeSync",
    "unmapped_items": "item not known", "ambiguous": "several lots fit",
}


def _per_day(qs, field, tz, **aggs):
    return {r["d"]: r for r in qs.annotate(d=TruncDate(field, tzinfo=tz)).values("d").annotate(**aggs)}


def _series(channel: Channel, first, last, tz) -> list[dict]:
    """One dict per day from first to last: site_ms, site_checks, calls, call_errors, call_ms, diffs, kinds."""
    start = datetime.combine(first, dtime.min, tzinfo=tz)
    end = datetime.combine(last + timedelta(days=1), dtime.min, tzinfo=tz)
    site = _per_day(SiteCheck.objects.filter(channel=channel, at__gte=start, at__lt=end), "at", tz,
                    n=Count("id"), ms=Avg("ms", filter=Q(ok=True)))
    api = _per_day(ApiCall.objects.filter(channel=channel, at__gte=start, at__lt=end), "at", tz,
                   n=Count("id"), err=Count("id", filter=Q(status_code__isnull=True) | Q(status_code__gte=400)),
                   ms=Avg("duration_ms"))
    checks = {}
    for job in (JobRun.objects.filter(name=f"shadow_compare:{channel.name}", status=JobRun.Status.OK,
                                      started_at__gte=start, started_at__lt=end)
                .order_by("started_at").only("started_at", "summary")):
        counts = (job.summary or {}).get("counts", {})
        checks[timezone.localtime(job.started_at, tz).date()] = {  # the last check of a day counts
            "kinds": {k: counts.get(k) or 0 for k in CHECK_KINDS}, "job": job.pk}
    out, d = [], first
    while d <= last:
        s, a, c = site.get(d), api.get(d), checks.get(d)
        out.append({
            "day": d, "site_checks": s["n"] if s else 0,
            "site_ms": round(s["ms"]) if s and s["ms"] is not None else None,
            "calls": a["n"] if a else 0, "call_errors": a["err"] if a else 0,
            "call_ms": round(a["ms"]) if a and a["ms"] is not None else None,
            "diffs": sum(c["kinds"].values()) if c else None, "kinds": c["kinds"] if c else {},
            "job": c["job"] if c else None,
        })
        d += timedelta(days=1)
    return out


def _avg(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values)) if values else None


def _weekly(days: list[dict]) -> list[dict]:
    """Group days into weeks (Monday first) for the year view: averages per day within the week."""
    weeks = []
    for d in days:
        monday = d["day"] - timedelta(days=d["day"].weekday())
        if not weeks or weeks[-1]["day"] != monday:
            weeks.append({"day": monday, "end": monday, "_": []})
        weeks[-1]["_"].append(d)
        weeks[-1]["end"] = d["day"]
    out = []
    for w in weeks:
        ds = w.pop("_")
        kinds = {}
        checked = [x for x in ds if x["diffs"] is not None]
        for x in checked:
            for k, n in x["kinds"].items():
                kinds[k] = kinds.get(k, 0) + n
        out.append({**w, "site_ms": _avg([x["site_ms"] for x in ds]), "site_checks": sum(x["site_checks"] for x in ds),
                    "calls": _avg([x["calls"] for x in ds]), "call_errors": sum(x["call_errors"] for x in ds),
                    "call_ms": _avg([x["call_ms"] for x in ds]),
                    "diffs": _avg([x["diffs"] for x in checked]) if checked else None,
                    "job": checked[-1]["job"] if checked else None,
                    "kinds": {k: round(n / len(checked)) for k, n in kinds.items()} if checked else {}})
    return out


def _bars(points, key, ceiling=None):
    """Bar heights in % of the highest value (or the ceiling, e.g. the call budget)."""
    top = max([p[key] or 0 for p in points] + [ceiling or 0]) or 1
    return [{**p, "value": p[key], "pct": round(100 * (p[key] or 0) / top, 1) if p[key] is not None else None}
            for p in points], top


def _trend(now, before, lower_is_better=True):
    """Change against the period before, in %, and whether that is good."""
    if now is None or not before:
        return None
    pct = round(100 * (now - before) / before)
    return {"pct": pct, "good": (pct <= 0) if lower_is_better else (pct >= 0), "flat": abs(pct) < 5}


def trends(channel: Channel, period: str = "month") -> dict:
    period = period if period in PERIODS else "month"
    tz = timezone.get_current_timezone()
    today = timezone.localdate()
    n = PERIODS[period]
    first = today - timedelta(days=n - 1)
    days = _series(channel, first - timedelta(days=n), today, tz)
    before, days = days[:n], days[n:]
    points = _weekly(days) if period == "year" else days
    site, site_top = _bars(points, "site_ms")
    calls, calls_top = _bars(points, "calls", channel.daily_call_budget)
    diffs, diffs_top = _bars(points, "diffs")
    checked = [d for d in days if d["diffs"] is not None]
    checked_before = [d for d in before if d["diffs"] is not None]
    nums = {
        "site_ms": _avg([d["site_ms"] for d in days]), "site_ms_before": _avg([d["site_ms"] for d in before]),
        "calls": _avg([d["calls"] for d in days if d["calls"]]),
        "calls_before": _avg([d["calls"] for d in before if d["calls"]]),
        "call_errors": sum(d["call_errors"] for d in days),
        "diffs": _avg([d["diffs"] for d in checked]), "diffs_before": _avg([d["diffs"] for d in checked_before]),
        "diffs_last": checked[-1]["diffs"] if checked else None, "checks": len(checked),
    }
    nums["site_trend"] = _trend(nums["site_ms"], nums["site_ms_before"])
    nums["calls_trend"] = _trend(nums["calls"], nums["calls_before"])
    nums["diffs_trend"] = _trend(nums["diffs"], nums["diffs_before"])
    return {"channel": channel, "period": period, "weekly": period == "year", "first": first,
            "site_bars": site, "site_top": site_top, "calls_bars": calls, "calls_top": calls_top, "diffs_bars": diffs,
            "diffs_top": diffs_top, "budget": channel.daily_call_budget,
            "budget_pct": round(100 * channel.daily_call_budget / calls_top, 1) if channel.daily_call_budget else None,
            "kind_labels": CHECK_KINDS, **nums}


def _shop_days(first, last, tz):
    """Per day: stock snapshot (levels) and orders / items sold / revenue (EUR) placed that day."""
    from django.db.models import DecimalField, ExpressionWrapper, F, Sum

    from apps.inventory.models import StockSnapshot
    from apps.sales.models import OrderLine, SalesOrder

    start = datetime.combine(first, dtime.min, tzinfo=tz)
    end = datetime.combine(last + timedelta(days=1), dtime.min, tzinfo=tz)
    snaps = {s.day: s for s in StockSnapshot.objects.filter(day__gte=first, day__lte=last)}
    orders = SalesOrder.objects.filter(ordered_at__gte=start, ordered_at__lt=end).exclude(
        status=SalesOrder.Status.CANCELLED)
    per_order = _per_day(orders, "ordered_at", tz, n=Count("id"))
    money = DecimalField(max_digits=16, decimal_places=4)
    lines = _per_day(OrderLine.objects.filter(order__in=orders), "order__ordered_at", tz,
                     units=Sum("quantity"),
                     eur=Sum(ExpressionWrapper(F("unit_price") * F("quantity") * F("order__fx_rate"), output_field=money)))
    out, d = [], first
    while d <= last:
        s, o, li = snaps.get(d), per_order.get(d), lines.get(d)
        row = {"day": d, "lots": s.lots if s else None, "items": s.items if s else None,
               "units": s.units if s else None, "sell": float(s.sell_value) if s else None,
               "cost": float(s.cost_value) if s else None,
               "per_day": float(s.revenue_per_day) if s else None}
        if s:  # sales as frozen in that night's snapshot
            row.update(orders=s.orders, sold=s.units_sold, revenue=float(s.revenue))
        else:  # before the first snapshot: counted from the orders
            row.update(orders=o["n"] if o else 0, sold=(li["units"] or 0) if li else 0,
                       revenue=float(li["eur"] or 0) if li else 0.0)
        out.append(row)
        d += timedelta(days=1)
    return out


LEVELS = ("lots", "items", "units", "sell", "cost", "per_day")
FLOWS = ("orders", "sold", "revenue")


def _shop_weekly(days):
    weeks = []
    for d in days:
        monday = d["day"] - timedelta(days=d["day"].weekday())
        if not weeks or weeks[-1]["day"] != monday:
            weeks.append({"day": monday, **{k: None for k in LEVELS}, **{k: 0 for k in FLOWS}})
        w = weeks[-1]
        for k in LEVELS:  # stock: the last known level of the week
            if d[k] is not None:
                w[k] = d[k]
        for k in FLOWS:  # sales: the week's total
            w[k] += d[k]
    return weeks


def shop_trends(period: str = "month") -> dict:
    """Stock and sales over the period: stock levels from the daily snapshots (kept with no end date) and
    sales from the orders, each compared with the period before."""
    from apps.inventory.snapshot import take

    take()  # today so far; the night run writes the full day
    period = period if period in PERIODS else "month"
    tz = timezone.get_current_timezone()
    today = timezone.localdate()
    n = PERIODS[period]
    first = today - timedelta(days=n - 1)
    days = _shop_days(first - timedelta(days=n), today, tz)
    before, days = days[:n], days[n:]
    points = _shop_weekly(days) if period == "year" else days
    out = {"period": period, "weekly": period == "year", "first": first}
    for k in LEVELS:  # level now vs the last level of the period before
        bars, top = _bars(points, k)
        now = next((d[k] for d in reversed(days) if d[k] is not None), None)
        was = next((d[k] for d in reversed(before) if d[k] is not None), None)
        start = next((d[k] for d in days if d[k] is not None), None)
        out[k] = {"bars": bars, "top": top, "now": now, "trend": _trend(now, was if was is not None else None, False),
                  "since": None if was is not None or start in (None, now) else _trend(now, start, False),
                  "known": sum(1 for d in days if d[k] is not None)}
    for k in FLOWS:  # total over the period vs the period before
        bars, top = _bars(points, k)
        total, total_before = sum(d[k] for d in days), sum(d[k] for d in before)
        out[k] = {"bars": bars, "top": top, "now": total, "trend": _trend(total, total_before, False),
                  "since": None}
    out["first_snapshot"] = next((d["day"] for d in days if d["units"] is not None), None)
    return out
