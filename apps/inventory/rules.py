"""Settings › Inventory applied: bin codes, the old bin of a lot that comes back, and what a new lot gets."""

from .models import InventorySettings, Lot, LotLocation, StockMovement


def codes(raw: str, settings: InventorySettings | None = None) -> list[str]:
    """The bin codes in a location field ("A12, B3"), cleaned the shop's way (uppercase), each once."""
    from apps.bricqer.importer import _split_locations

    settings = settings or InventorySettings.current()
    return list(dict.fromkeys(c for c in (settings.clean_code(x) for x in _split_locations(raw)) if c))


def old_bins(item_id, color_id, condition, completeness, lot: Lot | None = None) -> list[str]:
    """Where this item (same colour and condition) was kept last: the bins of the lot, else of the newest
    other lot of it (sold out or archived), else the last bin stock went to."""
    if lot is not None:
        now = list(LotLocation.objects.filter(lot=lot).order_by("-is_primary", "location__code")
                   .values_list("location__code", flat=True))
        if now:
            return now
    same = Lot.objects.filter(item_id=item_id, color_id=color_id, condition=condition, completeness=completeness)
    for other in same.exclude(pk=getattr(lot, "pk", None)).order_by("-updated_at", "-pk")[:5]:
        bins = list(LotLocation.objects.filter(lot=other).order_by("-is_primary", "location__code")
                    .values_list("location__code", flat=True))
        if bins:
            return bins
    last = (StockMovement.objects.filter(lot__in=same).exclude(to_location=None).order_by("-at", "-id")
            .values_list("to_location__code", flat=True).first())
    return [last] if last else []


def lock_for_comment(comments: str, settings: InventorySettings | None = None) -> bool:
    settings = settings or InventorySettings.current()
    return settings.lock_price_with_comment and bool((comments or "").strip())


def archive_sold_out(now=None, settings: InventorySettings | None = None) -> int:
    """Settings › Inventory: archive lots that have had no stock for the set number of months. They keep their
    bins, price and history; the Inventory list and price checks skip them, and when the item is bought again
    it goes to their old bin."""
    from datetime import timedelta

    from django.db.models import Max, Q, Sum
    from django.utils import timezone

    settings = settings or InventorySettings.current()
    if not settings.archive_after_months:
        return 0
    cutoff = (now or timezone.now()) - timedelta(days=30 * settings.archive_after_months)
    stale = (Lot.objects.filter(status=Lot.Status.ACTIVE)
             .annotate(stock=Sum("batches__quantity_remaining"))
             .filter(Q(stock=0) | Q(stock__isnull=True))
             .annotate(last=Max("movements__at"))
             .filter(Q(last__lt=cutoff) | Q(last__isnull=True, created_at__lt=cutoff)))
    ids = list(stale.values_list("pk", flat=True))
    return Lot.objects.filter(pk__in=ids).update(status=Lot.Status.ARCHIVED, updated_at=timezone.now())
