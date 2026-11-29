from django.core.management.base import BaseCommand

from apps.core.fx import fetch_ecb


class Command(BaseCommand):
    help = "Store today's ECB exchange rates (or the last 90 days with --last-90-days)."

    def add_arguments(self, parser):
        parser.add_argument("--last-90-days", action="store_true")

    def handle(self, *args, last_90_days=False, **options):
        created = fetch_ecb(last_90_days=last_90_days)
        self.stdout.write(f"{created} new rates stored")
