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
