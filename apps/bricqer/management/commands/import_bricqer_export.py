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

        parser.add_argument(
            "--refresh", action="store_true",
            help="Also update existing Bricqer lots from this (newer, full) export: prices, comments, bins, "
                 "remaining quantities; batches no longer in the file go to 0.",
        )
        parser.add_argument("--force", action="store_true",
                            help="With --refresh: accept a file that empties more than 20%% of the batches")

    def handle(self, csv_path: Path, correction_purchases: str, refresh: bool, force: bool, **options):
        if not csv_path.exists():
            raise CommandError(f"File not found: {csv_path}")
        corrections = {int(n) for n in correction_purchases.split(",") if n.strip()}
        try:
            report = import_export(csv_path, correction_purchases=corrections, refresh=refresh, force=force)
        except ImportFormatError as exc:
            raise CommandError(str(exc)) from exc
        for line in report.as_lines():
            self.stdout.write(line)
