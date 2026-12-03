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
    key = f"channel:{bl_channel.pk}:down"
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
