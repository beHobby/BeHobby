from datetime import date, timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.inventory.snapshot import take


class Command(BaseCommand):
    help = ("Store a day's stock (lots, items, units, value) and sales (orders, units, revenue) for the trends. "
            "Runs at 04:30 for the day before; --day YYYY-MM-DD or --today for another day.")

    def add_arguments(self, parser):
        parser.add_argument("--day", type=date.fromisoformat)
        parser.add_argument("--today", action="store_true")

    def handle(self, *args, **options):
        today = timezone.localdate()
        snap = take(options["day"] or (today if options["today"] else today - timedelta(days=1)))
        self.stdout.write(str(snap))
