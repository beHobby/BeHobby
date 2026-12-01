from django.contrib.auth import get_user_model

from apps.core.models import JobRun


def test_differences_download(client, db):
    JobRun.objects.create(name="shadow_compare:BrickLink", status="ok", summary={
        "channel": "BrickLink",
        "examples": {"quantity_differences": [{"item": "P3001", "color_id": 11, "condition": "U", "lot_id": 5,
                                               "external_id": "502", "our_quantity": 100, "remote_quantity": 90}]},
    })
    JobRun.objects.create(name="outbox:BrickLink", status="ok", summary={})
    admin = get_user_model().objects.create_superuser("yves", "y@example.org", "pw")
    client.force_login(admin)
    response = client.post("/admin/core/jobrun/", {
        "action": "download_differences", "_selected_action": list(JobRun.objects.values_list("pk", flat=True)),
    })
    body = response.content.decode("utf-8-sig").splitlines()
    assert body[0].startswith("channel;difference;item")
    assert body[1].startswith("BrickLink;Quantity differs;P3001;11;U;;5;502;100;90")
    assert len(body) == 2


def test_mark_stopped(client, db):
    stale = JobRun.objects.create(name="shadow_compare:behobby.com")
    done = JobRun.objects.create(name="shadow_compare:BrickLink", status="ok")
    client.force_login(get_user_model().objects.create_superuser("yves", "y@example.org", "pw"))
    client.post("/admin/core/jobrun/", {"action": "mark_stopped", "_selected_action": [stale.pk, done.pk]})
    stale.refresh_from_db(), done.refresh_from_db()
    assert (stale.status, done.status) == ("failed", "ok") and stale.finished_at is not None


def test_an_interrupted_compare_is_not_left_running(db):
    import pytest
    from apps.channels.models import Channel
    from apps.channels.shadow import compare_inventory

    class Interrupted:
        def fetch_inventory(self):
            raise KeyboardInterrupt

    channel = Channel.objects.create(name="behobby.com", kind="woocommerce", credentials_ref="WOOCOMMERCE")
    with pytest.raises(KeyboardInterrupt):
        compare_inventory(channel, Interrupted())
    job = JobRun.objects.get()
    assert (job.status, job.error) == ("failed", "KeyboardInterrupt")
