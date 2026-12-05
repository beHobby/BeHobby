from django.core.management.base import BaseCommand

from apps.purchasing import part_out


class Command(BaseCommand):
    help = "Fetch BrickLink prices for new parts of open part-outs (also runs with process_outbox every 5 minutes)."

    def add_arguments(self, parser):
        parser.add_argument("--calls", type=int, default=300, help="Most BrickLink calls this run")

    def handle(self, *args, calls=300, **options):
        for line in part_out.auto_fetch(calls=calls) or ["Nothing to price."]:
            self.stdout.write(line)
