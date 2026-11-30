from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from apps.catalog.models import CatalogExternalId, CatalogItem
from apps.channels.adapters import adapter_for
from apps.channels.models import Channel
from apps.inventory.models import Lot


class Command(BaseCommand):
    help = ("Map BrickOwl colours to BrickLink colours, look up the BrickOwl id (BOID) of every item we stock "
            "that has none yet, then pair BrickOwl lots we still can't place with our unlinked lots (same "
            "condition, colour, quantity and price). One BrickOwl call per item; safe to stop and run again.")

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=0, help="Look up at most this many items (0 = all)")

    def handle(self, *args, limit=0, **options):
        adapter = adapter_for(Channel.objects.get(kind=Channel.Kind.BRICKOWL))
        self.stdout.write(f"Colours mapped: {adapter.sync_colors()}")

        # 1. Our items -> BOID (by BrickLink number)
        todo = (CatalogItem.objects.filter(Exists(Lot.objects.filter(item=OuterRef("pk"))))
                .exclude(Exists(CatalogExternalId.objects.filter(item=OuterRef("pk"), marketplace="brickowl")))
                .order_by("item_type", "number"))
        if limit:
            todo = todo[:limit]
        found = missing = 0
        for n, item in enumerate(todo, 1):
            if adapter.lookup_boid(item):
                found += 1
            else:
                missing += 1
            if n % 250 == 0:
                self.stdout.write(f"  {n} looked up ({found} found)")
        self.stdout.write(f"Items mapped: {found}, not found on BrickOwl: {missing}")

        # 2. BrickOwl lots whose BOID we still don't know: pair them with our unlinked lots
        #    (BrickOwl's own BOID lookup is closed to normal API keys).
        unknown = [r for r in adapter.fetch_inventory() if r.item_type is None]
        paired, unpaired = adapter.pair_unknown(unknown)
        self.stdout.write(f"BrickOwl lots not mapped: {len(unknown)}, paired with our stock: {paired}")
        for r in unpaired:
            self.stdout.write(f"  no single fit: BOID {r.remote_item_id} {r.condition} qty {r.quantity} "
                              f"price {r.price}")
