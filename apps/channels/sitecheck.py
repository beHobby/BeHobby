"""Is each marketplace's public website up? One GET of its home page every 5 minutes,
kept for a year.

Up = an answer below HTTP 500 within the timeout (a 403 from bot protection still means the site
answers). Slow = up but slower than SLOW_MS. Down = 5xx, timeout or no connection.
"""

import time
from datetime import timedelta
from urllib.parse import urlsplit

import requests
from django.utils import timezone

from apps.core.version import USER_AGENT

from .models import Channel, SiteCheck

TIMEOUT = 15
SLOW_MS = 5000
KEEP_DAYS = 365  # Yves 3 Dec: a year of history (~105,000 rows per marketplace)
DEFAULT_URLS = {
    Channel.Kind.BRICKLINK: "https://www.bricklink.com/",
    Channel.Kind.BRICKOWL: "https://www.brickowl.com/",
    Channel.Kind.EBAY: "https://www.ebay.com/",
    Channel.Kind.BOLCOM: "https://www.bol.com/",
}


def url_for(channel: Channel) -> str:
    if channel.site_url:
        return channel.site_url
    if channel.kind in DEFAULT_URLS:
        return DEFAULT_URLS[channel.kind]
    if channel.base_url:  # a shop of our own (WooCommerce): its home page
        parts = urlsplit(channel.base_url)
        return f"{parts.scheme}://{parts.netloc}/"
    return ""


def check(channel: Channel, session=None) -> SiteCheck | None:
    url = url_for(channel)
    if not url:
        return None
    session = session or requests.Session()
    started = time.monotonic()
    code, error = None, ""
    try:
        r = session.get(url, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT}, allow_redirects=True)
        code = r.status_code
    except requests.Timeout:
        error = f"No answer within {TIMEOUT} s"
    except requests.RequestException as exc:
        error = str(exc)[:300]
    ms = round((time.monotonic() - started) * 1000)
    ok = code is not None and code < 500
    if code is not None and not ok:
        error = f"HTTP {code}"
    return SiteCheck.objects.create(channel=channel, url=url, ok=ok, status_code=code, ms=ms, error=error)


def check_all(session=None) -> list[SiteCheck]:
    from .status import HIDDEN_KINDS

    out = [c for ch in Channel.objects.exclude(kind__in=HIDDEN_KINDS).order_by("name")
           if (c := check(ch, session)) is not None]
    SiteCheck.objects.filter(at__lt=timezone.now() - timedelta(days=KEEP_DAYS)).delete()
    return out


def summary(channel: Channel) -> dict:
    """Last check, uptime over 24 h, since when it is down."""
    rows = list(SiteCheck.objects.filter(channel=channel, at__gte=timezone.now() - timedelta(hours=24))
                .values("at", "ok", "ms", "status_code", "error", "url"))
    if not rows:
        return {}
    last = rows[0]
    down_since = None
    if not last["ok"]:
        for r in rows:
            if r["ok"]:
                break
            down_since = r["at"]
    up = sum(1 for r in rows if r["ok"])
    state = "down" if not last["ok"] else ("slow" if (last["ms"] or 0) > SLOW_MS else "up")
    return {"last": last, "state": state, "uptime": round(100 * up / len(rows), 1), "checks": len(rows),
            "down_since": down_since, "bars": [{"at": r["at"], "ok": r["ok"], "ms": r["ms"], "slow": r["ok"] and (r["ms"] or 0) > SLOW_MS,
                      "error": r["error"]} for r in reversed(rows[:48])]}


PERIODS = {"month": 30, "quarter": 91, "year": KEEP_DAYS}  # Yves 3 Dec: view by month, quarter or year


def history(channel: Channel, day=None, period: str = "month") -> dict:
    """The website history of one marketplace: per day (counted in the database) over KEEP_DAYS, per month,
    and for the chosen period (month / quarter / year) its numbers and outages; for `day` (a date) its checks
    one by one, grouped per hour."""
    from datetime import datetime, time as dtime

    from django.db.models import Avg, Count, Max, Q
    from django.db.models.functions import TruncDate

    tz = timezone.get_current_timezone()
    today = timezone.localdate()
    first = today - timedelta(days=KEEP_DAYS - 1)
    start = datetime.combine(first, dtime.min, tzinfo=tz)
    qs = SiteCheck.objects.filter(channel=channel, at__gte=start)
    ok_q = Q(ok=True)
    per_day = {r["d"]: r for r in qs.annotate(d=TruncDate("at", tzinfo=tz)).values("d").annotate(
        n=Count("id"), down=Count("id", filter=~ok_q), slow=Count("id", filter=ok_q & Q(ms__gt=SLOW_MS)),
        avg=Avg("ms", filter=ok_q), mx=Max("ms", filter=ok_q))}
    days = []
    for i in range(KEEP_DAYS - 1, -1, -1):
        d = today - timedelta(days=i)
        r = per_day.get(d)
        n, down, slow = (r["n"], r["down"], r["slow"]) if r else (0, 0, 0)
        days.append({"day": d, "checks": n, "down": down, "slow": slow,
                     "uptime": round(100 * (n - down) / n, 1) if n else None,
                     "avg_ms": round(r["avg"]) if r and r["avg"] is not None else None,
                     "max_ms": r["mx"] if r else None,
                     "state": "none" if not n else "down" if down else "slow" if slow else "up"})
    months = []  # newest month first, each with its days by day number
    for d in days:
        key = (d["day"].year, d["day"].month)
        if not months or months[-1]["key"] != key:
            months.append({"key": key, "first": d["day"], "days": {}, "checks": 0, "down": 0})
        m = months[-1]
        m["days"][d["day"].day] = d
        m["checks"] += d["checks"]
        m["down"] += d["down"]
    for m in months:
        m["cells"] = [m["days"].get(n) for n in range(1, 32)]
        m["uptime"] = round(100 * (m["checks"] - m["down"]) / m["checks"], 2) if m["checks"] else None
    months.reverse()

    period = period if period in PERIODS else "month"
    pfirst = today - timedelta(days=PERIODS[period] - 1)
    pqs = qs.filter(at__gte=datetime.combine(pfirst, dtime.min, tzinfo=tz))
    outages, current = [], None  # failed checks less than 2 intervals apart = one outage
    for r in pqs.filter(ok=False).order_by("at").values("at", "error"):
        at = timezone.localtime(r["at"])
        if current is None or at - current["end"] > timedelta(minutes=11):
            current = {"start": at, "end": at, "checks": 0, "errors": []}
            outages.append(current)
        current["end"], current["checks"] = at, current["checks"] + 1
        if r["error"] and r["error"] not in current["errors"]:
            current["errors"].append(r["error"])
    outages.reverse()
    for o in outages[:100]:
        back = qs.filter(ok=True, at__gt=o["end"]).order_by("at").values_list("at", flat=True).first()
        o["back"] = timezone.localtime(back) if back else None
        o["minutes"] = round(((o["back"] or timezone.localtime()) - o["start"]).total_seconds() / 60)

    total = pqs.aggregate(n=Count("id"), up=Count("id", filter=ok_q), avg=Avg("ms", filter=ok_q))
    out = {"url": url_for(channel), "days": days, "last30": days[-30:], "months": months,
           "period": period, "period_days": days[-PERIODS[period]:], "outages": outages[:100],
           "outage_count": len(outages), "checks": total["n"],
           "uptime": round(100 * total["up"] / total["n"], 2) if total["n"] else None,
           "avg_ms": round(total["avg"]) if total["avg"] is not None else None, "since": pfirst,
           "day": day, "hours": [], "day_summary": None}
    if day is not None:
        hours = {h: [] for h in range(24)}
        for r in qs.filter(at__date=day).order_by("at").values("at", "ok", "ms", "error") if first <= day <= today else []:
            r["at"] = timezone.localtime(r["at"])
            r["slow"] = r["ok"] and (r["ms"] or 0) > SLOW_MS
            hours[r["at"].hour].append(r)
        out["hours"] = [{"hour": h, "checks": c} for h, c in hours.items()]
        out["day_summary"] = next((s for s in days if s["day"] == day), None)
    return out
