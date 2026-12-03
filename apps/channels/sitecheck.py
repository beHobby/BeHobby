"""Is each marketplace's public website up? One GET of its home page every 5 minutes.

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
KEEP_DAYS = 30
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


def history(channel: Channel, day=None) -> dict:
    """The website history of one marketplace: one entry per day of the last KEEP_DAYS days (uptime,
    response times, outages), and for `day` (a date) its checks one by one, grouped per hour."""
    from datetime import datetime, time as dtime

    tz = timezone.get_current_timezone()
    today = timezone.localdate()
    start = datetime.combine(today - timedelta(days=KEEP_DAYS - 1), dtime.min, tzinfo=tz)
    rows = list(SiteCheck.objects.filter(channel=channel, at__gte=start).order_by("at")
                .values("at", "ok", "ms", "status_code", "error"))
    days = {today - timedelta(days=i): [] for i in range(KEEP_DAYS - 1, -1, -1)}
    for r in rows:
        r["at"] = timezone.localtime(r["at"])
        r["slow"] = r["ok"] and (r["ms"] or 0) > SLOW_MS
        days.setdefault(r["at"].date(), []).append(r)
    summary = []
    for d, checks in days.items():
        ms = sorted(c["ms"] for c in checks if c["ok"] and c["ms"] is not None)
        down = sum(1 for c in checks if not c["ok"])
        slow = sum(1 for c in checks if c["slow"])
        summary.append({
            "day": d, "checks": len(checks), "down": down, "slow": slow,
            "uptime": round(100 * (len(checks) - down) / len(checks), 1) if checks else None,
            "avg_ms": round(sum(ms) / len(ms)) if ms else None, "max_ms": ms[-1] if ms else None,
            "state": "none" if not checks else "down" if down else "slow" if slow else "up"})
    outages, current = [], None
    for r in rows:  # consecutive failed checks = one outage
        if not r["ok"]:
            if current is None:
                current = {"start": r["at"], "end": r["at"], "checks": 0, "errors": []}
                outages.append(current)
            current["end"], current["checks"] = r["at"], current["checks"] + 1
            if r["error"] and r["error"] not in current["errors"]:
                current["errors"].append(r["error"])
        elif current is not None:
            current["back"] = r["at"]
            current = None
    for o in outages:
        o["minutes"] = round(((o.get("back") or timezone.localtime()) - o["start"]).total_seconds() / 60)
    checked = [r for r in rows if r["ok"] and r["ms"] is not None]
    out = {"url": url_for(channel), "days": summary, "outages": list(reversed(outages)),
           "uptime": round(100 * sum(1 for r in rows if r["ok"]) / len(rows), 2) if rows else None,
           "checks": len(rows), "avg_ms": round(sum(r["ms"] for r in checked) / len(checked)) if checked else None,
           "day": day, "hours": []}
    if day is not None:
        hours = {h: [] for h in range(24)}
        for r in days.get(day, []):
            hours[r["at"].hour].append(r)
        out["hours"] = [{"hour": h, "checks": c} for h, c in hours.items()]
        out["day_summary"] = next((s for s in summary if s["day"] == day), None)
    return out
