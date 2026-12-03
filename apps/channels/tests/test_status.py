from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.channels import status as st
from apps.channels.models import Channel, IgnoredAlert, Listing, SyncOutbox
from apps.core.models import JobRun


@pytest.fixture
def staff(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True))
    return client


def test_next_run_follows_the_timers():
    now = datetime(2026, 12, 3, 10, 13, tzinfo=st.BRUSSELS)
    assert st.ORDERS.next_run(now).strftime("%H:%M") == "10:20"
    assert st.OUTBOX.next_run(now).strftime("%H:%M") == "10:15"
    assert st.PRICEGUIDE.next_run(now).strftime("%d %H:%M") == "04 03:15"  # tomorrow night
    assert st.FX.next_run(now).strftime("%d %H:%M") == "03 17:30"  # later today


def test_health_and_problems(stock, bl_channel):
    bl_channel.status, bl_channel.last_error = Channel.Status.DOWN, "HTTP 503"
    bl_channel.save()
    listing = Listing.objects.create(channel=bl_channel, lot=stock["part"], external_id="1")
    SyncOutbox.objects.create(listing=listing, quantity=1, price=Decimal("0.05"), status=SyncOutbox.Status.FAILED,
                              last_error="BrickLink 400 invalid price")
    JobRun.objects.create(name=f"shadow_compare:{bl_channel.name}", status=JobRun.Status.OK,
                          summary={"remote_lots": 10, "matched": 9, "remote_units": 100, "our_units_listed": 103,
                                   "counts": {"quantity_differences": 2, "price_differences": 0}})
    s = st.channel_statuses()[0]
    assert (s.health, s.health_label, s.failed) == ("down", "Offline", 1)
    assert s.check_differences == [("quantity differs", 2)]
    found = {p.key.split(":")[0]: p for p in st.problems()}
    assert found["channel"].level == "bad" and "HTTP 503" in found["channel"].detail
    assert "invalid price" in found["outbox_failed"].detail
    assert found["check"].title == "BrickLink and BeSync differ: 2 quantity differs"
    assert "no_location" in found and "late" in found  # the stock fixture has no bins; no job ever ran
    assert st.problem_count() == 2  # offline + changes not sent


def test_ignore_archive_and_alert_again(staff, bl_channel):
    bl_channel.status = Channel.Status.DOWN
    bl_channel.save()
    url = reverse("sales:status")
    page = staff.get(url)
    assert "BrickLink is offline" in page.content.decode()
    key = f"channel:{bl_channel.pk}"
    staff.post(url, {"action": "ignore", "key": key, "title": "BrickLink is offline", "note": "maintenance"})
    page = staff.get(url)
    assert all(p.key != key for p in page.context["problems"]) and page.context["ignored_now"][0].key == key
    assert st.problem_count() == 0
    assert "maintenance" in page.content.decode()  # kept in the archive
    # the problem goes away: the ignore ends as solved, so a new outage alerts again
    Channel.objects.filter(pk=bl_channel.pk).update(status=Channel.Status.OK, last_ok_at=timezone.now())
    staff.get(url)
    a = IgnoredAlert.objects.get()
    assert a.cleared_reason == "solved" and a.cleared_at
    Channel.objects.filter(pk=bl_channel.pk).update(status=Channel.Status.DOWN)
    assert any(p.key == key for p in staff.get(url).context["problems"])
    # "Show again" from the archive
    staff.post(url, {"action": "ignore", "key": key, "title": "x"})
    new = IgnoredAlert.objects.filter(cleared_at__isnull=True).get()
    staff.post(url, {"action": "restore", "pk": new.pk})
    new.refresh_from_db()
    assert new.cleared_reason == "restored"


def test_page_and_menu(staff, bl_channel):
    JobRun.objects.create(name=f"order_import:{bl_channel.name}", status=JobRun.Status.OK, summary={"fetched": 3},
                          finished_at=timezone.now())
    html = staff.get(reverse("sales:status")).content.decode()
    assert "Marketplaces" in html and "Background jobs" in html and "3 read" in html
    assert f'href="{reverse("sales:status")}"' in html  # Status in the top menu
    timeline = {j["schedule"].key: j for j in st.timeline()}
    assert not timeline["orders"]["late"] and timeline["outbox"]["late"]


class FakeSite:
    def __init__(self, codes):
        self.codes, self.urls = codes, []

    def get(self, url, timeout=None, headers=None, allow_redirects=True):
        import requests

        self.urls.append(url)
        code = self.codes.pop(0)
        if code is None:
            raise requests.ConnectionError("Connection refused")
        return type("R", (), {"status_code": code})()


def test_website_check(staff, bl_channel):
    from apps.channels import sitecheck

    woo = Channel.objects.create(name="behobby.com", kind=Channel.Kind.WOOCOMMERCE, base_url="https://behobby.com/wp-json")
    fake = FakeSite([200, 403, None, 200])  # BrickLink up; shop answers 403 (bot protection) = up
    sitecheck.check_all(fake)
    assert fake.urls == ["https://www.bricklink.com/", "https://behobby.com/"]
    sitecheck.check_all(fake)  # BrickLink down, shop up
    s = {c.channel.name: c for c in st.channel_statuses()}
    assert s["BrickLink"].site["state"] == "down" and s["BrickLink"].site["uptime"] == 50.0
    assert s["behobby.com"].site["state"] == "up"
    found = {p.key: p for p in st.problems()}
    assert f"site_down:{bl_channel.pk}" in found and "Connection refused" in found[f"site_down:{bl_channel.pk}"].detail
    assert st.problem_count() == 1
    assert "Website: down" in staff.get(reverse("sales:status")).content.decode()
    assert woo.pk


def test_ignored_alert_shows_again_when_it_changes(staff, stock, bl_channel):
    url = reverse("sales:status")
    bl_channel.status, bl_channel.last_error = Channel.Status.DOWN, "Timeout after 30 s at 10:05"
    bl_channel.save()
    listing = Listing.objects.create(channel=bl_channel, lot=stock["part"], external_id="1")
    SyncOutbox.objects.create(listing=listing, quantity=1, price=Decimal("1"), status=SyncOutbox.Status.FAILED)
    for key in (f"channel:{bl_channel.pk}", f"outbox_failed:{bl_channel.pk}"):
        staff.post(url, {"action": "ignore", "key": key, "title": "x"})
    keys = lambda: {p.key for p in staff.get(url).context["problems"]}  # noqa: E731
    assert f"channel:{bl_channel.pk}" not in keys() and st.problem_count() == 0
    # same failure, other numbers: still ignored
    Channel.objects.filter(pk=bl_channel.pk).update(last_error="Timeout after 31 s at 10:15")
    assert f"channel:{bl_channel.pk}" not in keys() and st.problem_count() == 0
    # one more change failed, and the marketplace now answers with another error: both show again
    SyncOutbox.objects.create(listing=listing, quantity=2, price=Decimal("1"), status=SyncOutbox.Status.FAILED)
    assert st.problem_count() == 1  # the outbox count changed
    Channel.objects.filter(pk=bl_channel.pk).update(last_error="HTTP 401 invalid token")
    page = staff.get(url)
    assert {f"channel:{bl_channel.pk}", f"outbox_failed:{bl_channel.pk}"} <= {p.key for p in page.context["problems"]}
    assert "Changed since ignored" in page.content.decode()
    assert set(IgnoredAlert.objects.values_list("cleared_reason", flat=True)) == {"changed"}
    assert "Changed since ignored" in staff.get(url).content.decode()  # still marked on the next visit
    assert st.problem_count() == 2


def test_check_page_explains_and_downloads(staff, stock, bl_channel):
    from apps.catalog.models import CatalogItem, Color

    CatalogItem.objects.get_or_create(item_type="P", number="3001", defaults={"name": "Brick 2 x 4"})
    Color.objects.get_or_create(id=5, defaults={"name": "Red"})
    lot = stock["part"]
    job = JobRun.objects.create(name=f"shadow_compare:{bl_channel.name}", status=JobRun.Status.OK, summary={
        "remote_lots": 2, "matched": 1, "remote_units": 12, "our_units_listed": 10,
        "counts": {"quantity_differences": 1, "only_on_platform": 1},
        "examples": {"quantity_differences": [{"external_id": "111", "item": "P3001", "color_id": 5, "condition": "U",
                                               "completeness": "", "remote_quantity": 7, "remote_price": "0.1000",
                                               "lot_id": lot.pk, "our_quantity": 5}],
                     "only_on_platform": [{"external_id": "222", "item": "P3001", "color_id": 5, "condition": "N",
                                           "remote_quantity": 5, "remote_price": "0.2500"}]}})
    problem = next(p for p in st.problems() if p.key == f"check:{bl_channel.pk}")
    url = reverse("sales:status_check", args=[job.pk])
    assert problem.links == [("See the differences", url)] and "/admin/" not in str(problem.links)
    html = staff.get(url).content.decode()
    assert "What it means" in html and "Only on the marketplace" in html and "Brick 2 x 4" in html and "Red" in html
    assert reverse("inventory:lot", args=[lot.pk]) in html
    resp = staff.get(url, {"download": "all"})
    assert resp["Content-Disposition"].startswith('attachment; filename="besync-check-BrickLink-')
    lines = resp.content.decode("utf-8-sig").splitlines()
    assert lines[0].startswith("Marketplace;Difference;Item;Name;Colour;Condition;Marketplace lot ID;Quantity on the marketplace")
    assert len(lines) == 3
    lot_url = "http://testserver" + reverse("inventory:lot", args=[lot.pk])
    assert lines[1].startswith(f"BrickLink;Quantity differs;P3001;Brick 2 x 4;Red;Used;111;7;0,10;5;;{lot_url};Once BeSync")
    assert lines[2].startswith("BrickLink;Only on the marketplace;P3001;Brick 2 x 4;Red;New;222;5;0,25;"
                               "not in BeSync;not in BeSync;not in BeSync;Look for the item")
    assert "not in BeSync" in html
    # the Status tabs stay on the check page, and Status stays lit in the top menu
    assert 'data-tab="problems" class="on"' in html and f'href="{reverse("sales:status")}#marketplaces"' in html
    assert 'data-tab="marketplaces" class="on"' in staff.get(url, {"from": "marketplaces"}).content.decode()
    # every marketplace in one file
    Channel.objects.create(name="BrickOwl", kind=Channel.Kind.BRICKOWL)
    JobRun.objects.create(name="shadow_compare:BrickOwl", status=JobRun.Status.OK, summary={
        "counts": {"only_in_our_stock": 1}, "examples": {"only_in_our_stock": [
            {"lot_id": lot.pk, "item": "P3001", "color_id": 5, "condition": "U", "our_quantity": 5, "our_price": "0.1"}]}})
    both = staff.get(reverse("sales:status_check_all")).content.decode("utf-8-sig").splitlines()
    assert [l.split(";")[0] for l in both[1:]] == ["BrickLink", "BrickLink", "BrickOwl"]
    assert both[3].startswith("BrickOwl;Only in BeSync;P3001;Brick 2 x 4;Red;Used;not on BrickOwl;not on BrickOwl;not on BrickOwl;5;0,10;")
    assert len(staff.get(url, {"download": "only_on_platform"}).content.decode("utf-8-sig").splitlines()) == 2


def test_lot_page_lists_the_orders_that_reserve_it(staff, stock, bl_channel):
    from apps.sales.models import OrderLine, SalesOrder

    order = SalesOrder.objects.create(number=808, channel=bl_channel, channel_order_ref="12345",
                                      ordered_at=timezone.now(), status="to_pick")
    OrderLine.objects.create(order=order, lot=stock["part"], quantity=1, unit_price=Decimal("1"))
    html = staff.get(reverse("inventory:lot", args=[stock["part"].pk])).content.decode()
    assert 'href="#reserved">1 reserved' in html and "order 808</a> (BrickLink #12345" in html
    assert reverse("sales:order", args=[order.pk]) in html


def test_website_history(staff, bl_channel):
    from apps.channels import sitecheck
    from apps.channels.models import SiteCheck

    now = timezone.now()
    for minutes, ok, ms, err in [(60, True, 300, ""), (55, False, None, "HTTP 503"), (50, False, None, "HTTP 503"),
                                 (45, True, 6000, ""), (40, True, 400, "")]:
        c = SiteCheck.objects.create(channel=bl_channel, url="https://www.bricklink.com/", ok=ok, ms=ms, error=err)
        SiteCheck.objects.filter(pk=c.pk).update(at=now - timedelta(minutes=minutes))
    h = sitecheck.history(bl_channel, timezone.localdate())
    assert len(h["days"]) == sitecheck.KEEP_DAYS and h["days"][-1]["state"] == "down"
    [o] = h["outages"]
    assert (o["checks"], o["minutes"], o["errors"]) == (2, 10, ["HTTP 503"])
    assert h["uptime"] == 60.0 and sum(len(x["checks"]) for x in h["hours"]) == 5
    url = reverse("sales:status_site", args=[bl_channel.pk])
    html = staff.get(url).content.decode()
    assert "BrickLink website history" in html and "HTTP 503" in html and 'data-tab="marketplaces" class="on"' in html
    assert staff.get(url, {"day": "nonsense"}).status_code == 200
    assert len(h["period_days"]) == 30 and h["months"][0]["first"].month == timezone.localdate().month
    assert len(sitecheck.history(bl_channel, None, "quarter")["period_days"]) == 91
    y = staff.get(url, {"period": "year"}).content.decode()
    assert "Month by month" in y and 'class="on">Year' in y
    assert staff.get(url, {"period": "bogus"}).status_code == 200
    assert url in staff.get(reverse("sales:status")).content.decode()  # linked from the card


@pytest.mark.django_db
def test_trends(staff, bl_channel):
    from apps.channels import trends
    from apps.channels.models import ApiCall, SiteCheck
    from apps.core.models import JobRun

    SiteCheck.objects.create(channel=bl_channel, url="https://www.bricklink.com/", ok=True, ms=400)
    for _ in range(3):
        ApiCall.objects.create(channel=bl_channel, service="bricklink", method="GET", endpoint="/x", status_code=200)
    ApiCall.objects.create(channel=bl_channel, service="bricklink", method="GET", endpoint="/x", status_code=503)
    job = JobRun.objects.create(name=f"shadow_compare:{bl_channel.name}", status="ok",
                                summary={"counts": {"quantity_differences": 4, "price_differences": 2}})
    old = JobRun.objects.create(name=f"shadow_compare:{bl_channel.name}", status="ok",
                                summary={"counts": {"quantity_differences": 12}})
    JobRun.objects.filter(pk=old.pk).update(started_at=timezone.now() - timedelta(days=40))
    t = trends.trends(bl_channel, "month")
    assert (t["site_ms"], t["calls"], t["call_errors"], t["diffs_last"]) == (400, 4, 1, 6)
    assert len(t["site_bars"]) == 30 and t["site_bars"][-1]["pct"] == 100
    assert t["diffs_bars"][-1]["job"] == job.pk and t["diffs_trend"]["pct"] == -50 and t["diffs_trend"]["good"]
    assert len(trends.trends(bl_channel, "year")["calls_bars"]) in (53, 54)
    url = reverse("sales:status_trends")
    for period in ("month", "quarter", "year", "nonsense"):
        html = staff.get(url, {"period": period}).content.decode()
        assert "Home page answer time" in html and "50% vs before" in html or period != "month"
    assert url in staff.get(reverse("sales:status")).content.decode()
