"""BeSync's own health (Yves 3 Dec, for transparency): what an outside monitor (HetrixTools) sees, the gaps in
BeSync's own 5-minute heartbeat, the background jobs, incidents and the version running.

HetrixTools: set HETRIX_API_KEY on the server; HETRIX_MONITOR picks the monitor (its name or ID, default: the
one whose target is on app.behobby.com or whose name has "BeSync"). Read every 5 minutes with the website
checks; kept a year."""

import os
import subprocess
from datetime import datetime, time as dtime, timedelta
from functools import lru_cache

import requests
from django.conf import settings
from django.db import models
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from .models import Deploy, HealthPoll, Incident, JobRun
from .version import USER_AGENT

KEEP_DAYS = 365
TIMEOUT = 15
API = "https://api.hetrixtools.com"
UP_WORDS = {"up", "online", "ok", "operational", "1", "true"}
DOWN_WORDS = {"down", "offline", "0", "false", "error"}
JOB_LABELS = {  # JobRun name prefix: what users call it
    "order_import": "Order import", "outbox": "Marketplace sync", "shadow_compare": "Nightly marketplace check",
    "price_guide": "Price guide", "refresh_themes": "Themes", "fx": "Exchange rates",
}


# ---- HetrixTools ---------------------------------------------------------------------------------------------

def _lower(d):
    return {str(k).lower(): v for k, v in d.items()} if isinstance(d, dict) else {}


def _monitors(payload):
    """The monitor dicts in an API answer, whatever the API version wraps them in."""
    if isinstance(payload, list):
        out = []
        for x in payload:
            out += _monitors(x) if isinstance(x, list) else [x] if isinstance(x, dict) and _looks_like_monitor(x) else []
        return out
    if isinstance(payload, dict):
        for key in ("monitors", "data", "uptime_monitors", "results"):
            if key in payload:
                return _monitors(payload[key])
        if _looks_like_monitor(payload):
            return [payload]
    return []


def _looks_like_monitor(d):
    keys = set(_lower(d))
    return bool(keys & {"id", "monitor_id"}) and bool(keys & {"name", "target", "uptime_status", "status"})


def _pick(monitors, wanted=""):
    wanted = wanted.strip().lower()
    for m in monitors:
        m2 = _lower(m)
        if wanted and wanted in (str(m2.get("id", "")).lower(), str(m2.get("name", "")).lower()):
            return m2
    if wanted:
        return None
    for m in monitors:
        m2 = _lower(m)
        if "app.behobby.com" in str(m2.get("target", "")).lower() or "besync" in str(m2.get("name", "")).lower():
            return m2
    return None


def _number(v):
    try:
        return float(str(v).rstrip("%"))
    except (TypeError, ValueError):
        return None


def parse_monitor(m: dict) -> dict:
    """status, ok, uptime and ms from one monitor, tolerant of the field names of API v2 and v3."""
    status = next((str(m[k]) for k in ("uptime_status", "status", "monitor_status", "state") if m.get(k) not in (None, "")), "")
    word = status.strip().lower()
    ok = True if word in UP_WORDS else False if word in DOWN_WORDS else None
    uptime = next((_number(m[k]) for k in ("uptime", "uptime_percentage", "uptime_30d") if k in m), None)
    ms = None
    for k in ("response_time", "avg_response_time", "last_response_time"):
        if _number(m.get(k)) is not None:
            ms = int(_number(m[k]))
            break
    if ms is None and isinstance(m.get("locations"), dict):  # per-location answers: take the average
        times = [_number(_lower(v).get("response_time")) for v in m["locations"].values() if isinstance(v, dict)]
        times = [t for t in times if t is not None]
        ms = int(sum(times) / len(times)) if times else None
    return {"status": status[:40], "ok": ok, "uptime": uptime, "ms": ms}


def fetch(session=None) -> dict:
    """Ask HetrixTools for BeSync's monitor. Returns status/ok/uptime/ms, or error."""
    key = os.environ.get("HETRIX_API_KEY", "").strip()
    if not key:
        return {"error": "not set up"}
    s = session or requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    tries = [  # API v3 (Bearer key), then v2 (key in the path)
        (f"{API}/v3/uptime-monitors", {"Authorization": f"Bearer {key}"}),
        (f"{API}/v2/{key}/uptime/monitors/0/100/", {}),
    ]
    last = ""
    for url, headers in tries:
        try:
            r = s.get(url, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            last = type(e).__name__
            continue
        if r.status_code != 200:
            last = f"HTTP {r.status_code}"
            continue
        try:
            payload = r.json()
        except ValueError:
            last = "not JSON"
            continue
        monitors = _monitors(payload)
        if not monitors:
            last = "no monitors in the answer"
            continue
        m = _pick(monitors, os.environ.get("HETRIX_MONITOR", ""))
        if m is None:
            return {"error": "BeSync monitor not found (set HETRIX_MONITOR to its name or ID)"}
        return parse_monitor(m)
    return {"error": f"HetrixTools could not be read: {last}"}


def poll(session=None) -> HealthPoll | None:
    """One reading, stored. None when HetrixTools is not set up (nothing to store)."""
    r = fetch(session)
    if r.get("error") == "not set up":
        return None
    HealthPoll.objects.filter(at__lt=timezone.now() - timedelta(days=KEEP_DAYS)).delete()
    return HealthPoll.objects.create(source="hetrixtools", ok=r.get("ok") if "error" not in r else None,
                                     status=r.get("status", ""), uptime=r.get("uptime"), ms=r.get("ms"),
                                     error=r.get("error", "")[:300])


def configured() -> bool:
    return bool(os.environ.get("HETRIX_API_KEY", "").strip())


# ---- version -------------------------------------------------------------------------------------------------

@lru_cache(maxsize=1)
def running_commit() -> dict:
    try:
        out = subprocess.run(["git", "-C", str(settings.BASE_DIR), "log", "-1", "--format=%H%x1f%cI%x1f%s"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        commit, when, subject = out.split("\x1f", 2)
        return {"commit": commit, "at": datetime.fromisoformat(when), "subject": subject}
    except Exception:  # no git on the server, or not a checkout
        return {}


def record_deploy() -> None:
    c = running_commit()
    if c and not Deploy.objects.filter(commit=c["commit"]).exists():
        Deploy.objects.create(commit=c["commit"], committed_at=c["at"], subject=c["subject"][:300])


# ---- history -------------------------------------------------------------------------------------------------

def _heartbeats(start):
    """BeSync's own heartbeat: the 5-minute website checks it writes (whatever the marketplaces answer)."""
    from apps.channels.models import SiteCheck

    return SiteCheck.objects.filter(at__gte=start)


def _gaps(start, minutes=15):
    """Heartbeat gaps longer than `minutes` since start, found in the database (a year is ~400,000 rows)."""
    from django.db import connection

    from apps.channels.models import SiteCheck

    t = connection.ops.quote_name(SiteCheck._meta.db_table)
    with connection.cursor() as c:
        c.execute(f"SELECT prev, at FROM (SELECT at, LAG(at) OVER (ORDER BY at) AS prev FROM {t} WHERE at >= %s) x "
                  f"WHERE at - prev > %s ORDER BY at", [start, timedelta(minutes=minutes)])
        return c.fetchall()


def history(period: str = "month") -> dict:
    from apps.channels.sitecheck import PERIODS

    period = period if period in PERIODS else "month"
    tz = timezone.get_current_timezone()
    today = timezone.localdate()
    first = today - timedelta(days=PERIODS[period] - 1)
    start = datetime.combine(first, dtime.min, tzinfo=tz)
    polls = HealthPoll.objects.filter(at__gte=start)
    per_day = {r["d"]: r for r in polls.annotate(d=TruncDate("at", tzinfo=tz)).values("d").annotate(
        n=Count("id"), down=Count("id", filter=Q(ok=False)), unknown=Count("id", filter=Q(ok__isnull=True)))}
    beats = {r["d"]: r["n"] for r in _heartbeats(start).annotate(d=TruncDate("at", tzinfo=tz)).values("d")
             .annotate(n=Count("id"))}

    # Outages seen from outside: down readings less than 11 minutes apart are one outage
    outages, cur = [], None
    for at in polls.filter(ok=False).order_by("at").values_list("at", flat=True):
        at = timezone.localtime(at)
        if cur is None or at - cur["end"] > timedelta(minutes=11):
            cur = {"start": at, "end": at, "kind": "down"}
            outages.append(cur)
        cur["end"] = at
    # Gaps in the heartbeat: BeSync's background jobs did not run
    for prev, at in _gaps(start):
        outages.append({"start": timezone.localtime(prev), "end": timezone.localtime(at), "kind": "stopped"})
    for o in outages:
        if o["kind"] == "down":
            back = polls.filter(ok=True, at__gt=o["end"]).order_by("at").values_list("at", flat=True).first()
            o["back"] = timezone.localtime(back) if back else None
        else:
            o["back"] = o["end"]
        o["minutes"] = round(((o["back"] or timezone.localtime()) - o["start"]).total_seconds() / 60)
    outages.sort(key=lambda o: o["start"], reverse=True)

    days = []
    for i in range(PERIODS[period] - 1, -1, -1):
        d = today - timedelta(days=i)
        r = per_day.get(d)
        n, down, unknown = (r["n"], r["down"], r["unknown"]) if r else (0, 0, 0)
        known = n - unknown
        stopped = any(o["kind"] == "stopped" and o["start"].date() <= d <= o["back"].date() for o in outages)
        days.append({"day": d, "checks": n, "down": down, "beats": beats.get(d, 0), "stopped": stopped,
                     "uptime": round(100 * (known - down) / known, 2) if known else None,
                     "state": "down" if down else "slow" if stopped else "up" if known else
                              ("beat" if beats.get(d) else "none")})
    total = polls.aggregate(n=Count("id", filter=Q(ok__isnull=False)), down=Count("id", filter=Q(ok=False)))
    last = HealthPoll.objects.order_by("-at").first()
    return {"period": period, "first": first, "days": days, "outages": outages[:100], "outage_count": len(outages),
            "uptime": round(100 * (total["n"] - total["down"]) / total["n"], 3) if total["n"] else None,
            "readings": total["n"], "last": last, "configured": configured()}


STALE = timedelta(hours=2)  # a run still "running" after this never finished


def _job_runs(key: str, period: str):
    from apps.channels.sitecheck import PERIODS

    since = timezone.now() - timedelta(days=PERIODS.get(period, 30))
    return JobRun.objects.filter(Q(name=key) | Q(name__startswith=f"{key}:"), started_at__gte=since)


def _is_failed_q():
    return Q(status=JobRun.Status.FAILED) | Q(status=JobRun.Status.RUNNING, started_at__lt=timezone.now() - STALE)


def jobs(period: str = "month") -> list[dict]:
    """Per kind of background job over the period: runs, failed (incl. runs that never finished), success %."""
    from apps.channels.sitecheck import PERIODS

    since = timezone.now() - timedelta(days=PERIODS.get(period, 30))
    rows = {}
    qs = (JobRun.objects.filter(started_at__gte=since)
          .annotate(bad=models.Case(models.When(_is_failed_q(), then=models.Value(1)), default=models.Value(0)))
          .values_list("name", "status", "bad").annotate(n=Count("id")))
    for name, status, bad, n in qs:
        fam = name.split(":", 1)[0]
        r = rows.setdefault(fam, {"key": fam, "label": JOB_LABELS.get(fam, fam.replace("_", " ").capitalize()),
                                  "runs": 0, "failed": 0, "running": 0})
        r["runs"] += n
        if bad:
            r["failed"] += n
        elif status == JobRun.Status.RUNNING:
            r["running"] += n
    for r in rows.values():
        done = r["runs"] - r["running"]
        r["success"] = round(100 * (done - r["failed"]) / done, 2) if done else None
    return sorted(rows.values(), key=lambda r: r["label"])


def job_detail(key: str, period: str = "month") -> dict:
    """One kind of job over the period, for a shop to investigate: per marketplace, the kinds of failure with
    what they mean and what to do, and each failed run with what the marketplace's website did at that time."""
    from apps.channels.models import Channel, SiteCheck

    from .joberrors import KINDS, explain

    runs = _job_runs(key, period)
    per_market = {}
    for name, bad, n in (runs.annotate(bad=models.Case(models.When(_is_failed_q(), then=models.Value(1)),
                                                        default=models.Value(0)))
                         .values_list("name", "bad").annotate(n=Count("id"))):
        market = name.split(":", 1)[1] if ":" in name else ""
        m = per_market.setdefault(market, {"market": market, "runs": 0, "failed": 0})
        m["runs"] += n
        m["failed"] += n if bad else 0
    for m in per_market.values():
        m["success"] = round(100 * (m["runs"] - m["failed"]) / m["runs"], 2) if m["runs"] else None
    channels = {c.name: c for c in Channel.objects.all()}
    failed = []
    kinds = {}
    for job in runs.filter(_is_failed_q()).order_by("-started_at")[:200]:
        market = job.name.split(":", 1)[1] if ":" in job.name else ""
        e = explain(job.error, job.status)
        k = kinds.setdefault(e["key"], {**e, "count": 0, "markets": set()})
        k["count"] += 1
        k["markets"].add(market)
        site = None
        ch = channels.get(market)
        if ch:
            around = SiteCheck.objects.filter(channel=ch, at__gte=job.started_at - timedelta(minutes=10),
                                              at__lte=(job.finished_at or job.started_at) + timedelta(minutes=10))
            n_checks = around.count()
            down = around.filter(ok=False).count()
            site = {"channel": ch, "checks": n_checks, "down": down}
        failed.append({"job": job, "market": market, "explain": e, "site": site,
                       "seconds": round((job.finished_at - job.started_at).total_seconds())
                       if job.finished_at else None})
    for k in kinds.values():
        k["markets"] = sorted(k["markets"])
    total = sum(m["runs"] for m in per_market.values())
    bad = sum(m["failed"] for m in per_market.values())
    return {"key": key, "label": JOB_LABELS.get(key, key.replace("_", " ").capitalize()), "period": period,
            "markets": sorted(per_market.values(), key=lambda m: m["market"]), "runs": total, "failed_count": bad,
            "success": round(100 * (total - bad) / total, 2) if total else None,
            "kinds": sorted(kinds.values(), key=lambda k: -k["count"]), "failed": failed,
            "last_ok": runs.filter(status=JobRun.Status.OK).order_by("-started_at").first(),
            "kind_count": len(KINDS)}


def banner():
    """Open incidents and maintenance coming in the next 7 days, for the home page."""
    now = timezone.now()
    return list(Incident.objects.exclude(state=Incident.State.RESOLVED).filter(
        Q(kind=Incident.Kind.INCIDENT) | Q(starts_at__lte=now + timedelta(days=7))).exclude(
        kind=Incident.Kind.MAINTENANCE, ends_at__lt=now)[:3])


def badge() -> dict | None:
    """What the BeSync tab shows next to its name, most urgent first: down, open incident, maintenance going
    on, background runs that failed in the last 24 hours, maintenance coming up. None when all is well."""
    now = timezone.now()
    last = HealthPoll.objects.order_by("-at").first()
    if last and last.ok is False and now - last.at < timedelta(minutes=15):
        return {"text": "down", "level": "bad"}
    open_ = Incident.objects.exclude(state=Incident.State.RESOLVED)
    if open_.filter(kind=Incident.Kind.INCIDENT).exists():
        return {"text": "incident", "level": "bad"}
    maint = open_.filter(kind=Incident.Kind.MAINTENANCE).exclude(ends_at__lt=now)
    if maint.filter(starts_at__lte=now).exists():
        return {"text": "maintenance", "level": "info"}
    failed = JobRun.objects.filter(started_at__gte=now - timedelta(hours=24)).filter(_is_failed_q()).count()
    if failed:
        return {"text": f"{failed} failed", "level": "warn"}
    if maint.filter(starts_at__lte=now + timedelta(days=7)).exists():
        return {"text": "maintenance planned", "level": "info"}
    return None
