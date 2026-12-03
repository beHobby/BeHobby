from django.core.management.base import BaseCommand

from apps.inventory.rules import archive_sold_out


class Command(BaseCommand):
    help = "Archive lots sold out for longer than Settings › Inventory says (nothing when that is 0 = never)."

    def handle(self, *args, **options):
        self.stdout.write(f"Archived {archive_sold_out():,} sold-out lots.")
