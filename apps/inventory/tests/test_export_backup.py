import json
import zipfile
from decimal import Decimal

import pytest
from defusedxml import ElementTree as ET
from django.urls import reverse

from apps.inventory import backup
from apps.inventory.models import Location, Lot, LotLocation
from apps.purchasing.brickstore import parse_bsx


@pytest.fixture
def staff(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True))
    return client


@pytest.fixture
def backup_dir(settings, tmp_path):
    settings.BACKUP_DIR = str(tmp_path / "inv")
    settings.DB_BACKUP_DIR = str(tmp_path / "db")
    return tmp_path


def test_export_every_format(staff, stock):
    LotLocation.objects.create(lot=stock["part"], location=Location.objects.create(code="A12"))
    Lot.objects.filter(pk=stock["part"].pk).update(bulk=10, comments="Some scratches", is_listed=False)
    url = reverse("inventory:export")

    excel = staff.get(url, {"format": "excel"})
    assert excel["Content-Disposition"].startswith('attachment; filename="besync-inventory-')
    text = excel.content.decode("utf-8-sig")
    header, *rows = text.strip().splitlines()
    assert header.startswith("Lot;Type;Item no.;Name") and len(rows) == 2
    part_row = next(r for r in rows if ";3001;" in r).split(";")
    assert part_row[9] == "0,05" and part_row[16] == "A12" and part_row[15] == "stockroom"

    plain = staff.get(url, {"format": "csv", "type": "S"}).content.decode()
    assert "75367-1" in plain and "3001" not in plain and "499.99" in plain

    root = ET.fromstring(staff.get(url, {"format": "bricklink"}).content)
    items = {i.findtext("ITEMID"): i for i in root.findall("ITEM")}
    assert items["3001"].findtext("QTY") == "100" and items["3001"].findtext("REMARKS") == "A12"
    assert items["3001"].findtext("BULK") == "10" and items["3001"].findtext("STOCKROOM") == "Y"
    assert items["75367-1"].findtext("SUBCONDITION") == "C" and items["75367-1"].findtext("CONDITION") == "U"

    rows = {r.number: r for r in parse_bsx(staff.get(url, {"format": "bsx"}).content)}  # BeSync reads its own file
    assert rows["3001"].quantity == 100 and rows["3001"].location == "A12" and rows["3001"].cost == Decimal("0.0200")
    assert rows["75367-1"].completeness == "C" and rows["75367-1"].price == Decimal("499.990")


def test_backup_make_list_download_delete(staff, stock, backup_dir):
    path = backup.make(note="Before repricing", user="yves")
    with zipfile.ZipFile(path) as z:
        assert set(z.namelist()) == {"data.json", "lots.csv", "bricklink.xml", "manifest.json", "README.txt"}
        data = json.loads(z.read("data.json"))
        manifest = json.loads(z.read("manifest.json"))
    models = {row["model"] for row in data}
    assert {"inventory.lot", "inventory.stockbatch", "purchasing.purchase", "purchasing.purchaseline"} <= models
    assert manifest["lots_in_stock"] == 2 and manifest["pieces"] == 103 and manifest["tables"]["StockBatch"] == 3
    assert manifest["note"] == "Before repricing" and manifest["made_by"] == "yves"

    page = staff.get(reverse("inventory:backups"))
    assert page.status_code == 200 and "Before repricing" in page.content.decode()
    got = staff.get(reverse("inventory:backup_download", args=[path.name]))
    assert got.status_code == 200 and b"".join(got.streaming_content)[:2] == b"PK"
    for bad in ["../settings.py", "besync-inventory-2026-01-01-000000.zip", "x.zip"]:
        assert staff.get(reverse("inventory:backups") + bad).status_code == 404

    assert staff.post(reverse("inventory:backups"), {"action": "make", "note": "Before mass update"}).status_code == 302
    notes = {b.manifest["note"] for b in backup.backups()}
    assert notes == {"Before repricing", "Before mass update"}
    staff.post(reverse("inventory:backups"), {"action": "delete", "name": "../../etc/passwd"})
    assert len(backup.backups()) == 2
    staff.post(reverse("inventory:backups"), {"action": "delete", "name": path.name})
    assert [b.manifest["note"] for b in backup.backups()] == ["Before mass update"] and not path.exists()


def test_restore_puts_back_what_was_picked(staff, stock, backup_dir, bl_channel):
    from apps.catalog.models import CatalogItem
    from apps.channels.models import SyncOutbox
    from apps.inventory import restore, services
    from apps.inventory.models import LotPriceHistory, StockMovement

    part, set_lot = stock["part"], stock["set"]
    services.set_locations(part, ["A12"])
    before = backup.make(note="Before repricing")

    # what happens after the backup: repricing, a comment, a bin move, a sale, and a new lot
    Lot.objects.filter(pk=part.pk).update(price=Decimal("0.0900"), comments="oops")
    Lot.objects.filter(pk=set_lot.pk).update(price=Decimal("399.99"), sale_percent=10)
    services.set_locations(part, ["B1"])
    services.consume_fifo(Lot.objects.get(pk=part.pk), 30)
    newer = Lot.objects.create(item=CatalogItem.objects.create(item_type="P", number="3003", name="Brick 2 x 2"),
                               color=part.color, condition="N", price=Decimal("0.10"))

    page = staff.get(reverse("inventory:backup_restore", args=[before.name]))
    p = page.context["plan"]
    assert p.lots == 2 and p.counts == {"Price": 2, "Sale %": 1, "Comment": 1, "Locations": 1} and p.newer_lots == 1
    assert "Price: 0.0900 → 0.0500" in page.content.decode()

    only_prices = staff.get(reverse("inventory:backup_restore", args=[before.name]),
                            {"parts": "1", "part": ["prices", "quantities"]}).context["plan"]
    assert only_prices.counts == {"Price": 2, "Sale %": 1, "Qty": 1} and only_prices.units == 30

    got = staff.post(reverse("inventory:backup_restore", args=[before.name]), {"parts": "1", "part": ["prices", "details"]})
    assert got.status_code == 302
    part.refresh_from_db(), set_lot.refresh_from_db(), newer.refresh_from_db()
    assert part.price == Decimal("0.0500") and part.comments == "" and part.quantity == 70  # qty not picked
    assert set_lot.price == Decimal("499.99") and set_lot.sale_percent == 0 and newer.price == Decimal("0.10")
    assert list(part.locations.values_list("code", flat=True)) == ["B1"]  # locations not picked
    assert LotPriceHistory.objects.filter(source="restore").count() == 2
    assert SyncOutbox.objects.exists()  # marketplaces get the old prices
    notes = [b.manifest["note"] for b in backup.backups()]
    assert any(n.startswith("Before restoring the backup of") for n in notes)  # a restore can be undone

    restore.run(before.name, ["locations", "quantities"])
    part.refresh_from_db()
    assert part.quantity == 100 and list(part.locations.values_list("code", flat=True)) == ["A12"]
    assert StockMovement.objects.filter(lot=part, kind="correction", quantity=30).exists()


def test_upload_a_downloaded_backup(staff, stock, backup_dir):
    from django.core.files.uploadedfile import SimpleUploadedFile

    path = backup.make(note="Kept on my laptop")
    data = path.read_bytes()
    path.unlink()
    staff.post(reverse("inventory:backups"), {"action": "upload", "file": SimpleUploadedFile("x.zip", data)})
    assert [b.manifest["note"] for b in backup.backups()] == ["Kept on my laptop"]
    page = staff.post(reverse("inventory:backups"), {"action": "upload", "file": SimpleUploadedFile("x.zip", b"nope")},
                      follow=True)
    assert "not a BeSync inventory backup" in page.content.decode() and len(backup.backups()) == 1


def test_apply_price_formula_makes_a_backup_first(staff, stock, backup_dir):
    staff.post(reverse("inventory:pricing"), {"action": "apply", "backup": "1"})
    assert [b.manifest["note"] for b in backup.backups()] == ["Before applying the price formula"]
    staff.post(reverse("inventory:pricing"), {"action": "apply"})
    assert len(backup.backups()) == 1
