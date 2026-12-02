from django.core.management.base import BaseCommand
from django.db import transaction

from apps.sales.models import OrderLine


def find_duplicates():
    """[(new line, older batch-1 line)] created when an order imported before batches were kept was read again.

    The old import kept every line as batch 1; a re-import then added the later batches' lines again.
    A later-batch line is a duplicate when an older batch-1 line of the same order has the same lot or
    description, quantity and price, and isn't already matched to another duplicate.
    """
    pairs = []
    lines = (OrderLine.objects.filter(batch__gt=1).exclude(remote__has_key="added_by")
             .select_related("order").order_by("order_id", "id"))
    used = set()
    for line in lines:
        old = (OrderLine.objects.filter(order_id=line.order_id, batch=1, id__lt=line.id, quantity=line.quantity,
                                        unit_price=line.unit_price, lot_id=line.lot_id, description=line.description)
               .exclude(id__in=used).exclude(remote__has_key="added_by").order_by("-id").first())
        if old:
            used.add(old.id)
            pairs.append((line, old))
    return pairs


class Command(BaseCommand):
    help = "Remove order lines a re-import added twice (later batches of orders imported before batches were kept)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Make the changes (default: only show them)")

    def handle(self, *args, apply=False, **options):
        pairs = find_duplicates()
        for new, old in pairs:
            self.stdout.write(f"order #{new.order.number} ({new.order.channel_order_ref}): {new.description or new.lot_id}"
                              f" ×{new.quantity} — line {new.id} (batch {new.batch}) duplicates line {old.id}")
        if not pairs:
            self.stdout.write("No duplicated lines found.")
            return
        if not apply:
            self.stdout.write(f"{len(pairs)} duplicated line(s). Run again with --apply to fix them.")
            return
        with transaction.atomic():
            for new, old in pairs:
                old.batch = new.batch  # the older line keeps its picking progress and moves to the right batch
                old.picked_quantity = max(old.picked_quantity, new.picked_quantity)
                if not old.remote and new.remote:
                    old.remote = new.remote
                old.save(update_fields=["batch", "picked_quantity", "remote"])
                new.delete()
        self.stdout.write(f"Fixed {len(pairs)} line(s).")
