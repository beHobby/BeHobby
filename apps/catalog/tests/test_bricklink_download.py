import io
import zipfile
from decimal import Decimal

from apps.catalog.bricklink_download import import_catalog
from apps.catalog.models import CatalogExternalId, CatalogItem, Category, Color

CATEGORIES = b"""<?xml version="1.0" encoding="UTF-8"?><CATALOG>
<ITEM><CATEGORY>5</CATEGORY><CATEGORYNAME>Brick</CATEGORYNAME></ITEM>
<ITEM><CATEGORY>65</CATEGORY><CATEGORYNAME>Star Wars</CATEGORYNAME></ITEM></CATALOG>"""
COLORS = b"""<CATALOG><ITEM><COLOR>11</COLOR><COLORNAME>Black</COLORNAME><COLORRGB>212121</COLORRGB>
<COLORTYPE>Solid</COLORTYPE></ITEM><ITEM><COLOR>86</COLOR><COLORNAME>Light Bluish Gray</COLORNAME>
<COLORRGB>A0A5A9</COLORRGB><COLORTYPE>Solid</COLORTYPE></ITEM></CATALOG>"""
PARTS = b"""<CATALOG><ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>3001</ITEMID><ITEMNAME>Brick 2 x 4</ITEMNAME>
<CATEGORY>5</CATEGORY><ITEMYEAR>1958</ITEMYEAR><ITEMWEIGHT>2.32</ITEMWEIGHT><ITEMDIMX>2</ITEMDIMX>
<ITEMDIMY>4</ITEMDIMY><ITEMDIMZ>3</ITEMDIMZ></ITEM>
<ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>3002</ITEMID><ITEMNAME>Brick 2 x 3 &amp;#40;old&amp;#41;</ITEMNAME>
<CATEGORY>5</CATEGORY><ITEMYEAR>0</ITEMYEAR><ITEMWEIGHT>1.8</ITEMWEIGHT></ITEM></CATALOG>"""
SETS = b"""<CATALOG><ITEM><ITEMTYPE>S</ITEMTYPE><ITEMID>75367-1</ITEMID><ITEMNAME>Venator-Class Republic Attack Cruiser</ITEMNAME>
<CATEGORY>65</CATEGORY><ITEMYEAR>2023</ITEMYEAR><ITEMWEIGHT>7740</ITEMWEIGHT></ITEM></CATALOG>"""
CODES = b"""<CATALOG><ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>3001</ITEMID><COLOR>Black</COLOR><CODENAME>300126</CODENAME></ITEM>
<ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>9999</ITEMID><COLOR>Black</COLOR><CODENAME>1</CODENAME></ITEM></CATALOG>"""


def test_import_all_kinds_from_a_zip_and_report_stock_missing_from_catalogue(stock):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in [("Parts.xml", PARTS), ("Codes.xml", CODES), ("Sets.xml", SETS), ("cat.xml", CATEGORIES)]:
            zf.writestr(name, data)
    stock["set"].item.number = "75367"  # a typo in our stock, unknown to BrickLink
    stock["set"].item.save()
    report = import_catalog([("colors.xml", COLORS), ("all.zip", buf.getvalue())])

    part = CatalogItem.objects.get(item_type="P", number="3001")
    assert (part.name, part.category.name, part.year_released, part.weight_g, part.dimensions) == (
        "Brick 2 x 4", "Brick", 1958, Decimal("2.32"), "2 x 4 x 3")
    assert CatalogItem.objects.get(number="3002").name == "Brick 2 x 3 (old)"
    assert CatalogItem.objects.get(number="3002").year_released is None
    assert Color.objects.get(id=86).name == "Light Bluish Gray" and Color.objects.get(id=11).rgb == "212121"
    assert Category.objects.count() == 2
    assert list(CatalogExternalId.objects.filter(marketplace="lego").values_list("external_id", flat=True)) == ["300126"]
    assert report.codes == 1 and report.codes_skipped == 1
    assert report.items_created == {"P": 1, "S": 1} and report.items_updated == {"P": 1}
    assert [x.split()[0] for x in report.stocked_not_in_catalog] == ["S75367"]

    again = import_catalog([("Parts.xml", PARTS)])  # running it again changes nothing
    assert not again.items_created and not again.items_updated
    assert "Items: 2 read, all already up to date" in again.lines()


def test_admin_upload(client, db):
    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile

    client.force_login(get_user_model().objects.create_superuser("yves", "y@example.org", "pw"))
    assert b"Import BrickLink catalogue" in client.get("/admin/catalog/catalogitem/").content
    response = client.post("/admin/catalog/catalogitem/import-bricklink/", {
        "files": [SimpleUploadedFile("c.xml", CATEGORIES), SimpleUploadedFile("p.xml", PARTS)]})
    assert response.status_code == 200 and b"Part: 2 new" in response.content
    assert CatalogItem.objects.count() == 2
