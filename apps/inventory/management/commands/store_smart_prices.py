from django.core.management.base import BaseCommand

from apps.inventory.repricing import store_all


class Command(BaseCommand):
    help = "Work out the price formula's suggestion for every lot with stock and keep it (for the Inventory list)."

    def handle(self, *args, **options):
        self.stdout.write(f"{store_all():,} smart prices stored")
