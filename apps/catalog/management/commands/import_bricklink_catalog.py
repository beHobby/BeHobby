from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.catalog.bricklink_download import CatalogFileError, import_catalog


class Command(BaseCommand):
    help = "Import BrickLink catalogue downloads (XML files, zips or folders holding them)."

    def add_arguments(self, parser):
        parser.add_argument("paths", nargs="+")

    def handle(self, *args, paths, **options):
        files = []
        for p in map(Path, paths):
            for f in sorted(p.rglob("*")) if p.is_dir() else [p]:
                if f.is_file() and f.suffix.lower() in (".xml", ".zip", ".txt"):
                    files.append((f.name, f.read_bytes()))
        if not files:
            raise CommandError("No .xml or .zip files found")
        try:
            report = import_catalog(files)
        except CatalogFileError as exc:
            raise CommandError(str(exc)) from None
        for line in report.lines():
            self.stdout.write(line)
