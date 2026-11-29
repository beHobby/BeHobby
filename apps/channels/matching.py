"""Find our lot for a platform lot: first by the remembered external id, then by item key."""

from collections import defaultdict

from apps.inventory.models import Lot

from .models import Channel, Listing


def lot_key(item_type, number, color_id, condition, completeness, *, with_completeness=True):
    return (item_type, number, color_id, condition, completeness if with_completeness else None)


class LotMatcher:
    def __init__(self, channel: Channel):
        self.channel = channel
        self.with_completeness = channel.kind != Channel.Kind.WOOCOMMERCE  # Woo SKUs carry no completeness
        self.by_external = {
            l.external_id: l.lot_id
            for l in Listing.objects.filter(channel=channel).exclude(external_id="").only("external_id", "lot_id")
        }
        self.by_key = defaultdict(list)
        for lot in Lot.objects.exclude(status=Lot.Status.ARCHIVED).select_related("item").only(
            "id", "item__item_type", "item__number", "color_id", "condition", "completeness"
        ):
            self.by_key[self._key(lot.item.item_type, lot.item.number, lot.color_id, lot.condition,
                                  lot.completeness)].append(lot.id)

    def _key(self, item_type, number, color_id, condition, completeness):
        return lot_key(item_type, number, color_id, condition, completeness, with_completeness=self.with_completeness)

    def match(self, external_id, item_type, number, color_id, condition, completeness) -> tuple[int | None, str]:
        """Returns (lot id, how): how is 'external_id', 'key', 'ambiguous' or 'none'."""
        if external_id and external_id in self.by_external:
            return self.by_external[external_id], "external_id"
        if item_type is None:
            return None, "none"
        candidates = self.by_key.get(self._key(item_type, number, color_id, condition, completeness), [])
        if len(candidates) == 1:
            return candidates[0], "key"
        return None, "ambiguous" if candidates else "none"
