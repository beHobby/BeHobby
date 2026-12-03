"""The Status page: is each marketplace up, when did BeSync last talk to it and when is the next run,
and what needs attention.

Everything comes from what BeSync already records: Channel.status / last_ok_at / last_error (set on
every API call), ApiCall (daily budgets), JobRun (order import and outbox runs), SyncOutbox (changes
waiting to be sent). The schedules mirror deploy/systemd/*.timer.
"""

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Count, Max, Min, Q
from django.urls import reverse
from django.utils import timezone

from apps.core.models import FxRate, JobRun

from .http import calls_last_24h
from . import sitecheck
from .models import Channel, MarketInfo, SiteCheck, SyncOutbox

BRUSSELS = ZoneInfo("Europe/Brussels")
HIDDEN_KINDS = (Channel.Kind.MANUAL, Channel.Kind.STOREFRONT)


@dataclass
class Schedule:
    key: str
    label: str
    every_minutes: int = 0  # every N minutes, on the clock (:00, :10, ...)
    offset: int = 0  # minutes after that (:02, :07, ...)
    daily_at: time | None = None  # or once a day, Brussels time
    timer: str = ""

    def next_run(self, now: datetime) -> datetime:
        if self.every_minutes:
            local = now.astimezone(BRUSSELS).replace(second=0, microsecond=0)
            step = self.every_minutes - (local.minute - self.offset) % self.every_minutes
            return local + timedelta(minutes=step)
        local = now.astimezone(BRUSSELS)
        run = local.replace(hour=self.daily_at.hour, minute=self.daily_at.minute, second=0, microsecond=0)
        return run if run > local else run + timedelta(days=1)

    @property
    def late_after(self) -> timedelta:
        """When a run counts as missed: three intervals for the frequent jobs, a day and a half for nightly ones."""
        return timedelta(minutes=3 * self.every_minutes) if self.every_minutes else timedelta(hours=36)


ORDERS = Schedule("orders", "Order check", every_minutes=10, timer="behobby-orders.timer")
OUTBOX = Schedule("outbox", "Stock & price sync", every_minutes=5, timer="behobby-outbox.timer")
PRICEGUIDE = Schedule("priceguide", "BrickLink price guides", daily_at=time(3, 15), timer="behobby-priceguide.timer")
FX = Schedule("fx", "Exchange rates (ECB)", daily_at=time(17, 30), timer="behobby-fx.timer")
SITES = Schedule("sites", "Website check (home page of each marketplace)", every_minutes=5, offset=2,
                 timer="behobby-sites.timer")
CHECK = Schedule("check", "Marketplace check (BeSync vs each marketplace)", daily_at=time(4, 30), timer="behobby-check.timer")

CHECK_LABELS = {  # shadow_compare summary counts, in the words of the Status page
    "quantity_differences": "quantity differs",
    "reserved_differences": "open order not taken off",
    "price_differences": "price differs",
    "only_on_platform": "only on the marketplace",
    "only_in_our_stock": "only in BeSync",
    "unmapped_items": "item not mapped",
    "ambiguous": "several lots fit",
}


@dataclass
class Problem:
    key: str  # kind:subject, what an ignore is tied to
    level: str  # "bad" (red) or "warn" (orange)
    title: str
    detail: str = ""
    links: list = field(default_factory=list)  # [(label, url)]
    more: int = 0
    change: str = ""  # what makes it "the same problem": an ignore ends when this differs (count, error, outage)
    ignore: object = None
    changed_since: object = None  # the ignore that ended because this problem changed


@dataclass
class ChannelStatus:
    channel: Channel
    health: str  # up, errors, down, paused, unknown
    health_label: str
    calls_24h: int
    budget: int | None
    last_orders: JobRun | None
    last_sync: JobRun | None
    last_check: JobRun | None
    pending: int
    failed: int
    oldest_pending: datetime | None
    site: dict = field(default_factory=dict)

    @property
    def check(self) -> dict:
        """The last marketplace check: totals on both sides."""
        return (self.last_check.summary or {}) if self.last_check and self.last_check.status == JobRun.Status.OK else {}

    @property
    def check_differences(self) -> list[tuple[str, int]]:
        counts = self.check.get("counts", {})
        return [(label, counts[k]) for k, label in CHECK_LABELS.items() if counts.get(k)]

    @property
    def budget_pct(self) -> int | None:
        return min(100, round(100 * self.calls_24h / self.budget)) if self.budget else None


def _health(ch: Channel) -> tuple[str, str]:
    if ch.mode == Channel.Mode.PAUSED:
        return "paused", "Paused"
    if ch.status == Channel.Status.DOWN:
        return "down", "Offline"
    if ch.status == Channel.Status.DEGRADED:
        return "errors", "Errors"
    if ch.last_ok_at is None:
        return "unknown", "Not contacted yet"
    return "up", "Up and running"


def _last_job(prefix: str) -> JobRun | None:
    return JobRun.objects.filter(name__startswith=prefix).order_by("-started_at").first()


def channel_statuses() -> list[ChannelStatus]:
    out = []
    outbox = {r["listing__channel"]: r for r in SyncOutbox.objects.values("listing__channel").annotate(
        pending=Count("id", filter=Q(status=SyncOutbox.Status.PENDING)),
        failed=Count("id", filter=Q(status=SyncOutbox.Status.FAILED)),
        oldest=Min("created_at", filter=Q(status=SyncOutbox.Status.PENDING)))}
    for ch in Channel.objects.exclude(kind__in=HIDDEN_KINDS).order_by("name"):
        health, label = _health(ch)
        box = outbox.get(ch.pk, {})
        out.append(ChannelStatus(
            channel=ch, health=health, health_label=label, calls_24h=calls_last_24h(ch), budget=ch.daily_call_budget,
            last_orders=_last_job(f"order_import:{ch.name}"), last_sync=_last_job(f"outbox:{ch.name}"),
            last_check=_last_job(f"shadow_compare:{ch.name}"), site=sitecheck.summary(ch),
            pending=box.get("pending", 0), failed=box.get("failed", 0), oldest_pending=box.get("oldest")))
    return out


def timeline(now: datetime | None = None) -> list[dict]:
    """Last and next run of each background job."""
    now = now or timezone.now()
    last = {
        ORDERS.key: JobRun.objects.filter(name__startswith="order_import:").aggregate(m=Max("started_at"))["m"],
        OUTBOX.key: JobRun.objects.filter(name__startswith="outbox:").aggregate(m=Max("started_at"))["m"],
        PRICEGUIDE.key: MarketInfo.objects.aggregate(m=Max("fetched_at"))["m"],
        FX.key: None,
        SITES.key: SiteCheck.objects.aggregate(m=Max("at"))["m"],
        CHECK.key: JobRun.objects.filter(name__startswith="shadow_compare:").aggregate(m=Max("started_at"))["m"],
    }
    fx_day = FxRate.objects.aggregate(m=Max("date"))["m"]
    if fx_day:
        last[FX.key] = datetime.combine(fx_day, FX.daily_at, tzinfo=BRUSSELS)
    rows = []
    for s in (ORDERS, OUTBOX, SITES, CHECK, PRICEGUIDE, FX):
        when = last[s.key]
        late = when is None or now - when > s.late_after
        if s is FX and when is not None:  # the ECB publishes no rates at weekends and on TARGET holidays
            late = now - when > timedelta(days=4)
        rows.append({"schedule": s, "last": when, "next": s.next_run(now), "late": late,
                     "every": f"every {s.every_minutes} min" if s.every_minutes else f"daily at {s.daily_at:%H:%M}"})
    return rows


def _lot_link(lot) -> tuple[str, str]:
    name = f"{lot.item.item_type} {lot.item.number}" + (f" · {lot.color.name}" if lot.item.item_type == "P" and lot.color_id else "")
    return name, reverse("inventory:lot", args=[lot.pk])


def problems(statuses: list[ChannelStatus] | None = None, jobs: list[dict] | None = None) -> list[Problem]:
    from apps.core import vat
    from apps.inventory.models import Lot, LotLocation
    from apps.inventory.repricing import load_costs
    from apps.sales.models import OrderLine, SalesOrder

    statuses = channel_statuses() if statuses is None else statuses
    jobs = timeline() if jobs is None else jobs
    out: list[Problem] = []
    for s in statuses:
        ch = s.channel
        if s.health in ("down", "errors"):
            since = f" Last contact that worked: {timezone.localtime(ch.last_ok_at):%d/%m %H:%M}." if ch.last_ok_at else ""
            out.append(Problem(f"channel:{ch.pk}", "bad" if s.health == "down" else "warn", f"{ch.name} is {s.health_label.lower()}",
                               (ch.last_error[:300] or "No error text.") + since,
                               change=f"{s.health}|{_error_kind(ch.last_error)}"))
        if s.site.get("state") == "down":
            since = s.site["down_since"] or s.site["last"]["at"]
            out.append(Problem(f"site_down:{ch.pk}", "bad", f"The {ch.name} website is down",
                               f"{s.site['last']['url']} does not answer since {timezone.localtime(since):%d/%m %H:%M}: "
                               f"{s.site['last']['error']}", change=f"{since:%Y%m%d%H%M}"))  # a new outage
        elif s.site.get("state") == "slow":
            out.append(Problem(f"site_slow:{ch.pk}", "warn", f"The {ch.name} website is slow",
                               f"{s.site['last']['url']} took {s.site['last']['ms'] / 1000:.1f} s to answer."))
        if s.last_orders and s.last_orders.status == JobRun.Status.FAILED:
            out.append(Problem(f"orders_failed:{ch.pk}", "bad", f"Order check for {ch.name} failed",
                               f"{timezone.localtime(s.last_orders.started_at):%d/%m %H:%M}: {s.last_orders.error[:300]}",
                               change=_error_kind(s.last_orders.error)))
        if s.last_sync and s.last_sync.status == JobRun.Status.FAILED:
            out.append(Problem(f"sync_failed:{ch.pk}", "bad", f"Stock & price sync to {ch.name} failed",
                               f"{timezone.localtime(s.last_sync.started_at):%d/%m %H:%M}: {s.last_sync.error[:300]}",
                               change=_error_kind(s.last_sync.error)))
        if s.failed:
            rows = (SyncOutbox.objects.filter(listing__channel=ch, status=SyncOutbox.Status.FAILED)
                    .select_related("listing__lot__item", "listing__lot__color").order_by("-updated_at"))
            first = rows.first()
            out.append(Problem(f"outbox_failed:{ch.pk}", "bad", f"{s.failed} change{'s' if s.failed != 1 else ''} could not be sent to {ch.name}",
                               f"Last error: {first.last_error[:300]}" if first else "",
                               [_lot_link(r.listing.lot) for r in rows[:5]], max(0, s.failed - 5), change=str(s.failed)))
        if s.last_check and s.last_check.status == JobRun.Status.FAILED:
            out.append(Problem(f"check_failed:{ch.pk}", "warn", f"Marketplace check of {ch.name} failed",
                               f"{timezone.localtime(s.last_check.started_at):%d/%m %H:%M}: {s.last_check.error[:300]}",
                               change=_error_kind(s.last_check.error)))
        elif s.check_differences:
            counts = ", ".join(f"{n:,} {label}" for label, n in s.check_differences)
            out.append(Problem(f"check:{ch.pk}", "warn",
                               f"{ch.name} and BeSync differ: {counts}",
                               f"Marketplace check of {timezone.localtime(s.last_check.started_at):%d/%m %H:%M}. "
                               + ("While Bricqer still manages this marketplace, some differences are expected. "
                                  if ch.mode == Channel.Mode.SHADOW else "")
                               + "Open the check for what each difference means, the lots and a download.",
                               [("See the differences", reverse("sales:status_check", args=[s.last_check.pk]))],
                               change="-".join(str(n) for _, n in s.check_differences)))
        if s.pending and s.oldest_pending and timezone.now() - s.oldest_pending > timedelta(hours=1) \
                and ch.mode == Channel.Mode.LIVE:
            out.append(Problem(f"outbox_waiting:{ch.pk}", "warn", f"{s.pending} change{'s' if s.pending != 1 else ''} waiting for {ch.name}",
                               f"The oldest has waited since {timezone.localtime(s.oldest_pending):%d/%m %H:%M}.", change=str(s.pending)))
    for j in jobs:
        if j["late"]:
            s = j["schedule"]
            when = f"since {timezone.localtime(j['last']):%d/%m %H:%M}" if j["last"] else "yet"
            out.append(Problem(f"late:{s.key}", "warn", f"{s.label} has not run {when}",
                               f"It should run {j['every']}. Check it on the server: systemctl status {s.timer}"))

    open_states = (SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED)
    lines = (OrderLine.objects.filter(lot__isnull=True, order__status__in=open_states, order__archived_at__isnull=True)
             .select_related("order"))
    n = lines.count()
    if n:
        orders = list({l.order.pk: l.order for l in lines[:200]}.values())
        out.append(Problem("unlinked", "warn", f"{n} order line{'s' if n != 1 else ''} not linked to a lot",
                           "BeSync cannot take these from stock or show where to pick them. Link them on the order.",
                           [(f"Order {o.number}", reverse("sales:order", args=[o.pk])) for o in orders[:5]],
                           max(0, len(orders) - 5), change=str(n)))

    in_stock = list(Lot.objects.filter(status=Lot.Status.ACTIVE, batches__quantity_remaining__gt=0).distinct()
                    .select_related("item", "color"))
    costs = load_costs(in_stock)
    from apps.inventory.browse import floor_factor
    from apps.inventory.models import InventorySettings, PricingFormula

    floor = floor_factor()
    pct = PricingFormula.current().min_markup_pct
    below = [lot for lot in in_stock
             if (avg := costs.get(lot.pk, (0, None))[1]) is not None and lot.price is not None
             and lot.price < (Decimal(avg) * floor).quantize(Decimal("0.01"))]
    if below:
        what = f"cost + {Decimal(pct).normalize():f}% + VAT" if pct else "cost + VAT"
        out.append(Problem("below_cost", "warn", f"{len(below)} lot{'s' if len(below) != 1 else ''} priced below {what}",
                           "Your price floor (Settings › Inventory). Check the price, or set a min price with the "
                           "cost + VAT button.",
                           [_lot_link(l) for l in below[:4]] + [("See them all", reverse("inventory:list") + "?floor=below")],
                           max(0, len(below) - 4), change=str(len(below))))
    if InventorySettings.current().low_stock_alerts:
        from django.db.models import F, Sum
        from django.db.models.functions import Coalesce

        from apps.inventory.rules import low_stock_at

        low = list(Lot.objects.filter(status=Lot.Status.ACTIVE)
                   .annotate(low_at=low_stock_at(), stock=Coalesce(Sum("batches__quantity_remaining"), 0))
                   .filter(low_at__isnull=False, stock__lte=F("low_at")).select_related("item", "color"))
        if low:
            out.append(Problem("low_stock", "warn", f"{len(low)} lot{'s' if len(low) != 1 else ''} low on stock",
                               "At or under their \"low stock at\" quantity: time to buy more.",
                               [_lot_link(l) for l in low[:4]] + [("See them all", reverse("inventory:list") + "?low=yes&stock=all")],
                               max(0, len(low) - 4), change=str(len(low))))
    from apps.core import vat as vat_rules
    from apps.core.models import ShopProfile

    if not ShopProfile.current().oss_registered:
        oss = vat_rules.oss_sales()
        if oss["pct"] >= 80:
            out.append(Problem("oss_limit", "bad" if oss["pct"] >= 100 else "warn",
                               f"EU sales abroad at €{oss['total']:,.0f} of the €10,000 OSS limit ({oss['pct']:.0f}%)",
                               "Above €10,000 a year in sales to consumers in other EU countries, their own VAT applies: "
                               "register for the One-Stop Shop and switch it on in Settings › VAT.",
                               [("Settings › VAT", reverse("sales:settings") + "#vat")],
                               change=f"{int(oss['pct'] // 10)}"))
    located = set(LotLocation.objects.values_list("lot_id", flat=True))
    lost = [lot for lot in in_stock if lot.pk not in located]
    if lost:
        out.append(Problem("no_location", "warn", f"{len(lost)} lot{'s' if len(lost) != 1 else ''} in stock without a location",
                           "The picker cannot say where to find them.", [_lot_link(l) for l in lost[:5]],
                           max(0, len(lost) - 5), change=str(len(lost))))
    out.sort(key=lambda p: p.level != "bad")
    return out


def _error_kind(error: str) -> str:
    """The error without numbers (times, ids, durations), so the same failure counts as unchanged."""
    import re

    return re.sub(r"\d+", "#", (error or "").strip())[:120]


def split_ignored(found: list[Problem]) -> tuple[list[Problem], list[Problem]]:
    """(problems to show, problems someone ignored). An ignore ends when its problem is gone ("solved") or
    changed ("changed": another count, another error, a new outage), so the alert shows again."""
    from .models import IgnoredAlert

    active = {a.key: a for a in IgnoredAlert.objects.filter(cleared_at__isnull=True)}
    now_by_key = {p.key: p for p in found}
    gone = [a.pk for k, a in active.items() if k not in now_by_key]
    changed = [a for k, a in active.items() if k in now_by_key and a.change != now_by_key[k].change]
    if gone:
        IgnoredAlert.objects.filter(pk__in=gone).update(cleared_at=timezone.now(), cleared_reason="solved")
    if changed:
        IgnoredAlert.objects.filter(pk__in=[a.pk for a in changed]).update(cleared_at=timezone.now(),
                                                                         cleared_reason="changed")
    changed_keys = {a.key for a in changed}
    shown, hidden = [], []
    for p in found:
        if p.key in active and p.key not in changed_keys:
            p.ignore = active[p.key]
            hidden.append(p)
        else:
            shown.append(p)
    # "Changed since ignored" stays on the alert until someone ignores it again or it is solved
    last = {}
    for a in IgnoredAlert.objects.filter(key__in=[p.key for p in shown]).select_related("ignored_by").order_by("ignored_at"):
        last[a.key] = a
    for p in shown:
        a = last.get(p.key)
        p.changed_since = a if a and a.cleared_reason == "changed" else None
    return shown, hidden


def problem_count() -> int:
    """For the top menu: the red marketplace problems nobody ignored (or that changed since), cheap to compute."""
    from .models import IgnoredAlert

    found = {f"channel:{pk}": f"down|{_error_kind(err)}" for pk, err in Channel.objects.exclude(
        kind__in=HIDDEN_KINDS).filter(status=Channel.Status.DOWN).exclude(mode=Channel.Mode.PAUSED)
        .values_list("pk", "last_error")}
    found |= {f"outbox_failed:{r['listing__channel']}": str(r["n"]) for r in SyncOutbox.objects.filter(
        status=SyncOutbox.Status.FAILED).values("listing__channel").annotate(n=Count("id"))}
    for ch in Channel.objects.exclude(kind__in=HIDDEN_KINDS):
        if SiteCheck.objects.filter(channel=ch).values_list("ok", flat=True).first() is False:
            found[f"site_down:{ch.pk}"] = None  # the outage start is not cheap here: any ignore counts
    ignored = dict(IgnoredAlert.objects.filter(cleared_at__isnull=True, key__in=found).values_list("key", "change"))
    return sum(1 for k, change in found.items() if k not in ignored or (change is not None and ignored[k] != change))
