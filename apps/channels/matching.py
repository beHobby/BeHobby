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
        # behobby.com links made before colours were read by name can point at the wrong colour.
        self.recheck_links = channel.kind == Channel.Kind.WOOCOMMERCE
        self.by_external = {
            l.external_id: l.lot_id
            for l in Listing.objects.filter(channel=channel).exclude(external_id="").only("external_id", "lot_id")
        }
        self.by_key = defaultdict(list)
        self.by_loose_key = defaultdict(list)  # same, without completeness
        self.key_of = {}
        for lot in Lot.objects.exclude(status=Lot.Status.ARCHIVED).select_related("item").only(
            "id", "item__item_type", "item__number", "color_id", "condition", "completeness"
        ):
            key = self._key(lot.item.item_type, lot.item.number, lot.color_id, lot.condition, lot.completeness)
            self.by_key[key].append(lot.id)
            self.by_loose_key[key[:4]].append(lot.id)
            self.key_of[lot.id] = key

    def _key(self, item_type, number, color_id, condition, completeness):
        return lot_key(item_type, number, color_id, condition, completeness, with_completeness=self.with_completeness)

    def candidates(self, item_type, number, color_id, condition, completeness) -> list[int]:
        """Our lots that fit, exactly or else without completeness."""
        key = self._key(item_type, number, color_id, condition, completeness)
        return self.by_key.get(key) or self.by_loose_key.get(key[:4], [])

    def match(self, external_id, item_type, number, color_id, condition, completeness) -> tuple[int | None, str]:
        """Returns (lot id, how): how is 'external_id', 'key', 'ambiguous' or 'none'."""
        key = self._key(item_type, number, color_id, condition, completeness)
        if external_id and external_id in self.by_external:
            lot_id = self.by_external[external_id]
            # A remembered link is trusted unless the platform now clearly describes another item
            # (e.g. links made before behobby.com colours were read by name).
            if not self.recheck_links or item_type is None or self.key_of.get(lot_id) in (key, None):
                return lot_id, "external_id"
        if item_type is None:
            return None, "none"
        candidates = self.by_key.get(key, [])
        if not candidates:
            # Platforms don't always say sealed/complete the way Bricqer stored it (BrickOwl lists new
            # sets as plain "new"; ours are "new, sealed"). If only one of our lots fits once
            # completeness is left out, that is the one.
            candidates = self.by_loose_key.get(key[:4], [])
        if len(candidates) == 1:
            return candidates[0], "key"
        return None, "ambiguous" if candidates else "none"
