from django.core.management.base import BaseCommand

from apps.inventory.repricing import refresh_guides, store_all


class Command(BaseCommand):
    help = ("Fetch BrickLink price guides for the price formula, missing and oldest first, "
            "within the formula's daily call limit (or --calls).")

    def add_arguments(self, parser):
        parser.add_argument("--calls", type=int, default=None, help="Maximum BrickLink calls for this run")

    def handle(self, *args, calls=None, **options):
        r = refresh_guides(max_calls=calls)
        self.stdout.write(f"{r.fetched} price guides fetched ({r.world} also worldwide), {r.calls} calls, "
                          f"{r.left} still to fetch" + (f"; stopped: {r.stopped}" if r.stopped else ""))
        self.stdout.write(f"{store_all():,} smart prices stored")
