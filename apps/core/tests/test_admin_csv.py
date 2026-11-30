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
