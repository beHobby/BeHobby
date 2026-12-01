from pathlib import Path

import pytest
from django.contrib.auth.models import User

from apps.inventory import admin as inventory_admin
from apps.inventory.models import Lot

FIXTURE = Path(__file__).parents[2] / "bricqer" / "tests" / "fixtures" / "sample_export.csv"
URL = "/admin/inventory/lot/import-bricqer/"


@pytest.fixture
def admin_client(client, db):
    client.force_login(User.objects.create_superuser("yves", "y@example.org", "x"))
    return client


def test_upload_imports_and_starts_the_comparisons(admin_client, bl_channel, monkeypatch):
    started = []
    monkeypatch.setattr(inventory_admin.subprocess, "Popen", lambda args, **kw: started.append(args[-1]))
    with open(FIXTURE, "rb") as fh:
        page = admin_client.post(URL, {"file": fh, "compare": "on"})
    assert page.status_code == 200
    assert Lot.objects.count() == 4
    assert b"Lot prices changed" in page.content and b"Job runs" in page.content
    assert started == ["BrickLink"]

    with open(FIXTURE, "rb") as fh:  # the same file again changes nothing, no comparisons asked
        page = admin_client.post(URL, {"file": fh})
    assert b"Rows already imported:     6" in page.content and started == ["BrickLink"]


def test_a_wrong_file_shows_an_error(admin_client):
    from django.core.files.uploadedfile import SimpleUploadedFile
    page = admin_client.post(URL, {"file": SimpleUploadedFile("x.csv", b"a,b\n1,2\n")})
    assert b"Not a Bricqer unconsolidated export" in page.content
    assert Lot.objects.count() == 0


def test_lot_list_has_the_button(admin_client):
    assert URL.encode() in admin_client.get("/admin/inventory/lot/").content


def test_an_unexpected_error_is_shown_on_the_page(admin_client, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("database said no")
    monkeypatch.setattr(inventory_admin, "import_export", boom)
    with open(FIXTURE, "rb") as fh:
        page = admin_client.post(URL, {"file": fh})
    assert page.status_code == 200 and b"nothing was changed: RuntimeError: database said no" in page.content
