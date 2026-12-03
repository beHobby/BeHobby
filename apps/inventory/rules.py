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
