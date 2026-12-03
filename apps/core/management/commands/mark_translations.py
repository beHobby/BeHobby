"""Mark screen text in the templates for translation: `python manage.py mark_translations`.

Wraps plain texts in {% translate %} and texts with variables in {% blocktranslate %}. Run it after
adding a screen, then check the diff; texts it cannot mark safely are listed so a person can.
Admin templates are skipped (only BeSync staff see the admin).
"""

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.core.i18n_marking import mark


def screen_templates():
    roots = [Path(settings.BASE_DIR) / "templates", *sorted((Path(settings.BASE_DIR) / "apps").glob("*/templates"))]
    for root in roots:
        for path in sorted(root.rglob("*.html")):
            if "admin" in path.relative_to(root).parts:
                continue
            yield path


class Command(BaseCommand):
    help = "Mark screen text in the templates for translation."

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true", help="Only list what is not marked; change nothing.")

    def handle(self, *args, check=False, **options):
        total = 0
        for path in screen_templates():
            source = path.read_text()
            new, count, left = mark(source)
            rel = path.relative_to(settings.BASE_DIR)
            if count:
                total += count
                self.stdout.write(f"{rel}: {count} text(s) {'to mark' if check else 'marked'}")
                if not check:
                    path.write_text(new)
            for text in left:
                self.stdout.write(f"{rel}: needs a person: {text[:80]}")
        self.stdout.write(f"{total} text(s) {'to mark' if check else 'marked'}.")
