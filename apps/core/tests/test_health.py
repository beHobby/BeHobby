from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core import health
from apps.core.models import HealthPoll, Incident, JobRun


class FakeResp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, answers):
        self.answers, self.headers, self.urls = list(answers), {}, []

    def get(self, url, headers=None, timeout=None):
        self.urls.append(url)
        return self.answers.pop(0)


V3 = {"monitors": [{"id": "a1", "name": "BeHobby Home page", "target": "https://behobby.com", "uptime_status": "up"},
                   {"id": "b2", "name": "BeSync", "target": "https://app.behobby.com/health", "uptime_status": "down",
                    "uptime": "99.912", "locations": {"lon": {"response_time": 200}, "nyc": {"response_time": 400}}}]}
V2 = [[{"ID": "b2", "Name": "BeSync", "Target": "https://app.behobby.com/health", "Uptime_Status": "online",
        "Uptime": 100}], {"Total": 1}]


def test_fetch_reads_v3_then_falls_back_to_v2(monkeypatch):
    monkeypatch.setenv("HETRIX_API_KEY", "k")
    monkeypatch.delenv("HETRIX_MONITOR", raising=False)
    r = health.fetch(FakeSession([FakeResp(200, V3)]))
    assert r == {"status": "down", "ok": False, "uptime": 99.912, "ms": 300}
    s = FakeSession([FakeResp(404, {}), FakeResp(200, V2)])
    assert health.fetch(s) == {"status": "online", "ok": True, "uptime": 100.0, "ms": None}
    assert "/v2/k/uptime/monitors/" in s.urls[1]
    monkeypatch.setenv("HETRIX_MONITOR", "nope")
    assert "not found" in health.fetch(FakeSession([FakeResp(200, V3)]))["error"]


@pytest.mark.django_db
def test_poll_stores_and_skips_without_key(monkeypatch):
    monkeypatch.delenv("HETRIX_API_KEY", raising=False)
    assert health.poll() is None and not HealthPoll.objects.exists()
    monkeypatch.setenv("HETRIX_API_KEY", "k")
    p = health.poll(FakeSession([FakeResp(500, {}), FakeResp(500, {})]))
    assert p.ok is None and "HTTP 500" in p.error


def test_health_endpoint(client, db):
    r = client.get("/health")
    assert r.status_code == 200 and r.content == b"ok" and client.get("/health/").status_code == 200


@pytest.mark.django_db
def test_besync_tab_incidents_and_home_banner(client, django_user_model, monkeypatch):
    monkeypatch.setenv("HETRIX_API_KEY", "k")
    now = timezone.now()
    for minutes, ok in [(30, True), (25, False), (20, False), (15, True)]:
        p = HealthPoll.objects.create(ok=ok, status="up" if ok else "down")
        HealthPoll.objects.filter(pk=p.pk).update(at=now - timedelta(minutes=minutes))
    JobRun.objects.create(name="outbox:BrickLink", status="ok")
    JobRun.objects.create(name="outbox:BrickOwl", status="failed")
    h = health.history("month")
    assert h["uptime"] == 50.0 and [o["kind"] for o in h["outages"]] == ["down"]
    assert h["outages"][0]["minutes"] == 10 and h["days"][-1]["state"] == "down"
    [j] = health.jobs("month")
    assert (j["label"], j["runs"], j["failed"], j["success"]) == ("Marketplace sync", 2, 1, 50.0)

    user = django_user_model.objects.create_user("yves", password="x", is_staff=True, is_superuser=True)
    client.force_login(user)
    url = reverse("sales:status_besync")
    html = client.get(url, {"period": "year"}).content.decode()
    assert "Background jobs" in html and "Marketplace sync" in html and 'class="on">BeSync' in html
    client.post(url, {"kind": "incident", "state": "investigating", "title": "BrickLink sync delayed",
                      "starts_at": "", "text": "Looking into it"})
    inc = Incident.objects.get()
    assert inc.created_by == user and "BrickLink sync delayed" in client.get("/").content.decode()
    client.post(url, {"pk": inc.pk, "kind": "incident", "state": "resolved", "title": inc.title})
    inc.refresh_from_db()
    assert inc.ends_at and "BrickLink sync delayed" not in client.get("/").content.decode()

    staff = django_user_model.objects.create_user("shop", password="x", is_staff=True)
    client.force_login(staff)
    client.post(url, {"kind": "incident", "title": "nope"})
    assert Incident.objects.count() == 1  # only BeSync's own team posts notes


def test_job_errors_in_plain_words():
    from apps.core.joberrors import kind_of

    cases = {"BrickLink: ReadTimeout(HTTPSConnectionPool(...): Read timed out.)": "timeout",
             "BrickOwl: HTTP 503": "server_error", "BrickLink: HTTP 429": "rate_limited",
             "BrickLink: daily call budget of 5000 reached": "budget", "KeyboardInterrupt": "stopped",
             "BrickLink: HTTP 401: {\"meta\":{}}": "auth",
             "BrickLink: ConnectionError(Max retries exceeded)": "connection",
             "BrickOwl returned 100 orders, the maximum; older ones may be missing": "data",
             "division by zero": "other"}
    for error, kind in cases.items():
        assert kind_of(error) == kind, error
    assert kind_of("", "running") == "never_finished"


@pytest.mark.django_db
def test_job_detail_page(client, django_user_model, bl_channel):
    from apps.channels.models import SiteCheck

    ok = JobRun.objects.create(name=f"order_import:{bl_channel.name}", status="ok")
    bad = JobRun.objects.create(name=f"order_import:{bl_channel.name}", status="failed",
                                error=f"{bl_channel.name}: HTTP 503", finished_at=timezone.now())
    stuck = JobRun.objects.create(name=f"order_import:{bl_channel.name}", status="running")
    JobRun.objects.filter(pk=stuck.pk).update(started_at=timezone.now() - timedelta(hours=3))
    SiteCheck.objects.create(channel=bl_channel, url="https://www.bricklink.com/", ok=False, error="HTTP 503")
    [j] = health.jobs("month")
    assert (j["runs"], j["failed"]) == (3, 2)
    d = health.job_detail("order_import", "month")
    assert d["failed_count"] == 2 and {k["key"] for k in d["kinds"]} == {"server_error", "never_finished"}
    row = next(f for f in d["failed"] if f["job"].pk == bad.pk)
    assert row["site"]["down"] == 1 and d["last_ok"].pk == ok.pk

    client.force_login(django_user_model.objects.create_user("shop", password="x", is_staff=True))
    url = reverse("sales:status_besync_job", args=["order_import"])
    html = client.get(url, {"period": "quarter"}).content.decode()
    assert "Error on the marketplace&#x27;s side" in html and "Never finished" in html and "down (1 of 1" in html
    assert url in client.get(reverse("sales:status_besync")).content.decode()
    assert client.get(reverse("sales:status_besync_job", args=["nope"])).status_code == 404


@pytest.mark.django_db
def test_besync_pages_refresh_every_minute(client, django_user_model, bl_channel):
    client.force_login(django_user_model.objects.create_user("shop", password="x", is_staff=True))
    for url in (reverse("sales:status_besync"), reverse("sales:status_besync_job", args=["outbox"]),
                reverse("sales:status_site", args=[bl_channel.pk])):
        assert "location.reload()" in client.get(url).content.decode(), url


@pytest.mark.django_db
def test_besync_tab_badge(client, django_user_model):
    assert health.badge() is None
    j = JobRun.objects.create(name="outbox:BrickLink", status="failed", error="BrickLink: HTTP 503")
    assert health.badge() == {"text": "1 failed", "level": "warn"}
    Incident.objects.create(kind="maintenance", state="planned", title="Update",
                            starts_at=timezone.now() + timedelta(days=2))
    assert health.badge()["text"] == "1 failed"
    j.delete()
    assert health.badge() == {"text": "maintenance planned", "level": "info"}
    Incident.objects.create(title="Sync delayed", starts_at=timezone.now())
    assert health.badge() == {"text": "incident", "level": "bad"}
    HealthPoll.objects.create(ok=False, status="down")
    assert health.badge()["text"] == "down"
    client.force_login(django_user_model.objects.create_user("shop", password="x", is_staff=True))
    assert 'BeSync <span class="tn bad">down</span>' in client.get(reverse("sales:status")).content.decode()
