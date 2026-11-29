from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.bricqer.importer import ImportFormatError, import_export


class Command(BaseCommand):
    help = "Import Bricqer's unconsolidated inventory export (CSV) as opening stock, then print totals."

    def add_arguments(self, parser):
        parser.add_argument("csv_path", type=Path)
        parser.add_argument(
            "--correction-purchases",
            default="",
            help="Comma-separated Bricqer purchase numbers that only put existing stock back (e.g. 204,216)",
        )

    def handle(self, csv_path: Path, correction_purchases: str, **options):
        if not csv_path.exists():
            raise CommandError(f"File not found: {csv_path}")
        corrections = {int(n) for n in correction_purchases.split(",") if n.strip()}
        try:
            report = import_export(csv_path, correction_purchases=corrections)
        except ImportFormatError as exc:
            raise CommandError(str(exc)) from exc
        for line in report.as_lines():
            self.stdout.write(line)
