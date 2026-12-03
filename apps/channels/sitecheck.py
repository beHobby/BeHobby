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
            "down_since": down_since, "bars": [r["ok"] for r in reversed(rows[:48])]}
