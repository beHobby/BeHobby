import json

import pytest
from django.core.management import call_command
from django.urls import reverse

from apps.catalog import themes
from apps.catalog.models import CatalogItem, Category


class FakeBL:
    def _call(self, method, path, params=None, label=None):
        assert path == "/categories"
        return [{"category_id": 1068, "category_name": "Icons (Creator Expert & Advanced Models)", "parent_id": 0},
                {"category_id": 1122, "category_name": "Botanicals &#40;Botanical Collection&#41;", "parent_id": 1068},
                {"category_id": 65, "category_name": "Star Wars", "parent_id": 0},
                {"category_id": 158, "category_name": "Star Wars Episode 4/5/6", "parent_id": 65}]


def test_category_parents_come_from_the_api(db):
    Category.objects.create(id=1122, name="Botanicals (Botanical Collection)")
    assert themes.refresh_bl_categories(FakeBL()) == 2
    cat = Category.objects.get(id=1122)
    assert [c.name for c in cat.chain()] == ["Icons (Creator Expert & Advanced Models)",
                                             "Botanicals (Botanical Collection)"]
    assert themes.refresh_bl_categories(FakeBL()) == 0  # nothing changes the second time


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeBrickset:
    """Answers lists like Brickset; `lists=False` acts as if a comma-separated setNumber found nothing."""

    def __init__(self, lists=True):
        self.lists = lists
        self.asked = []
        self.known = {"75367-1": ("Star Wars", "Ultimate Collector Series", "Licensed"),
                      "10281-1": ("Icons", "Botanical Collection", "Model making")}

    def get(self, url, params=None, timeout=None):
        numbers = json.loads(params["params"])["setNumber"].split(",")
        self.asked.append(numbers)
        if len(numbers) > 1 and not self.lists:
            return FakeResponse({"status": "success", "matches": 0, "sets": []})
        sets = [{"number": n.split("-")[0], "numberVariant": int(n.split("-")[1]), "theme": t, "subtheme": st,
                 "themeGroup": g} for n in numbers if n in self.known for t, st, g in [self.known[n]]]
        return FakeResponse({"status": "success", "matches": len(sets), "sets": sets})


@pytest.mark.parametrize("lists", [True, False])
def test_brickset_themes_for_sets_in_stock(stock, monkeypatch, lists):
    monkeypatch.setenv("CHANNEL_BRICKSET_API_KEY", "bskey")
    bonsai = CatalogItem.objects.create(item_type="S", number="10281-1", name="Bonsai Tree")
    stock["set"].pk = None  # a second set lot, of the bonsai
    stock["set"].item = bonsai
    stock["set"].save()
    odd = CatalogItem.objects.create(item_type="S", number="comcon001-1", name="Promo")
    stock["part"].pk = None
    stock["part"].item = odd
    stock["part"].save()
    fake = FakeBrickset(lists=lists)
    r = themes.refresh_brickset_themes(session=fake)
    assert (r.found, r.missing, r.left) == (2, 1, 0)
    assert r.calls == (1 if lists else 4)  # one list call, or the list then one by one
    bonsai.refresh_from_db()
    assert (bonsai.theme, bonsai.subtheme, themes.theme_label(bonsai)) == (
        "Icons", "Botanical Collection", "Icons › Botanical Collection")
    assert not themes.theme_queue().exists()  # sets not on Brickset are not asked again
    assert themes.refresh_brickset_themes(session=fake).calls == 0


def test_brickset_stops_at_the_call_limit(stock, monkeypatch):
    monkeypatch.setenv("CHANNEL_BRICKSET_API_KEY", "bskey")
    r = themes.refresh_brickset_themes(max_calls=0, session=FakeBrickset())
    assert (r.calls, r.left, r.stopped) == (0, 1, "call limit")


def test_command_reports_without_brickset_key(stock, bl_channel, capsys):
    with pytest.raises(SystemExit):
        call_command("refresh_themes", "--skip-bricklink")
    assert "CHANNEL_BRICKSET_API_KEY" in capsys.readouterr().err


def test_lot_page_shows_category_chain_and_theme(client, django_user_model, stock):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True,
                                                             is_superuser=True))
    icons = Category.objects.create(id=1068, name="Icons")
    item = stock["set"].item
    item.category = Category.objects.create(id=1122, name="Botanicals", parent=icons)
    item.theme, item.subtheme = "Icons", "Botanical Collection"
    item.save()
    html = client.get(reverse("inventory:lot", args=[stock["set"].pk])).content.decode()
    assert "BrickLink: Icons › Botanicals" in html and "Brickset: Icons › Botanical Collection" in html
