from pathlib import Path

import pytest
from django.conf import settings
from django.template import Context, Template
from django.urls import reverse
from django.utils import translation

from apps.core.i18n_marking import mark, unmarked
from apps.core.management.commands.mark_translations import screen_templates
from apps.sales.models import PickerSettings


def test_every_screen_text_is_marked_for_translation():
    """New screens must be translatable: run `python manage.py mark_translations` and check the diff."""
    left = {}
    for path in screen_templates():
        texts = unmarked(path.read_text())
        if texts:
            left[str(path.relative_to(settings.BASE_DIR))] = texts[:5]
    assert left == {}


def test_every_language_offered_is_fully_translated():
    for code, _name in settings.LANGUAGES:
        if code.startswith("en"):
            continue
        po = Path(settings.BASE_DIR) / "locale" / code / "LC_MESSAGES" / "django.po"
        assert po.exists(), f"{code} is offered but has no translation file"
        text = po.read_text()
        assert 'msgstr ""\n\n' not in text.split("\n\n", 1)[1], f"{code} has untranslated texts"
        assert "#, fuzzy" not in text, f"{code} has fuzzy (unchecked) translations"


def test_marking_plain_text_variables_plurals_and_attributes():
    source = ('{% extends "x.html" %}<p>Hello there</p><input placeholder="Search lots">'
              '<span>{{ n }} order{{ n|pluralize }} to pick</span><em>by {{ b.made_by }}</em>'
              '<script>alert("Not this")</script><b>BrickLink</b><td>€{{ x }}</td>')
    new, count, left = mark(source)
    assert new.startswith('{% extends "x.html" %}{% load i18n %}')
    assert '<p>{% translate "Hello there" %}</p>' in new
    assert 'placeholder="{% translate "Search lots" %}"' in new
    assert ("{% blocktranslate count counter=n|count_of %}{{ counter }} order to pick{% plural %}"
            "{{ counter }} orders to pick{% endblocktranslate %}") in new
    assert "{% blocktranslate with made_by=b.made_by %}by {{ made_by }}{% endblocktranslate %}" in new
    assert 'alert("Not this")' in new and "<b>BrickLink</b>" in new and "<td>€{{ x }}</td>" in new
    assert count == 4 and left == [] and unmarked(new) == []
    # marking twice changes nothing
    assert mark(new)[1] == 0


def test_marked_text_renders_the_same_in_english():
    source = '<a class="x{% if hot %} hot{% endif %}">Messages &amp; notes</a><span>{{ n }} lot{{ n|pluralize }}</span>'
    new, _count, _left = mark(source)
    for n in (0, 1, 3):
        ctx = Context({"hot": True, "n": n})
        assert Template(new).render(ctx) == Template(source).render(ctx)


@pytest.mark.django_db
def test_user_picks_a_screen_language(client, django_user_model, settings):
    settings.LANGUAGES = [("en-gb", "English"), ("fr", "Français")]
    user = django_user_model.objects.create_user("yves", password="x", is_staff=True)
    client.force_login(user)
    page = client.get(reverse("sales:settings"))
    assert page.status_code == 200 and 'name="language"' in page.content.decode()
    client.post(reverse("sales:settings"), {"language": "fr", "labels": "letters", "confirm_with": "enter"})
    assert PickerSettings.objects.get(user=user).language == "fr"
    page = client.get(reverse("sales:settings"))
    assert page.wsgi_request.LANGUAGE_CODE == "fr" and '<html lang="fr">' in page.content.decode()
    client.post(reverse("sales:settings"), {"language": "xx", "labels": "letters", "confirm_with": "enter"})
    assert PickerSettings.objects.get(user=user).language == "fr"  # unknown language ignored
    translation.activate("en-gb")


def test_planned_languages_show_as_coming_soon(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("yves", password="x", is_staff=True))
    html = client.get(reverse("sales:settings")).content.decode()
    assert "Nederlands (coming soon)" in html and "Deutsch (coming soon)" in html
