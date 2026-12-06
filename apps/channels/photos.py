"""Send the own picture the shop chose as a lot's main picture to the marketplaces the shop ticked on the lot page, where possible.

* behobby.com (WooCommerce): yes, automatically. WooCommerce downloads the picture from BeSync's public picture
  link and puts it on the lot's variation (WooCommerce has one picture per variation, so the main one).
* Later marketplaces (eBay, Facebook Marketplace, Shopify...): one line in SUPPORT below.
* BrickLink and BrickOwl: their APIs have no picture upload (checked 6 Dec 2026: BrickLink only lets sellers upload
  on the website, max 800 x 600; BrickOwl's inventory API has no image field). The lot page offers the picture
  at the right size to upload by hand, and a tick to remember it was done.

Sent by process_outbox every few minutes, only on live channels and only for lots BeSync manages.
"""

from apps.inventory import photos as lot_photos
from apps.inventory.models import Lot

from .http import ChannelError, ChannelUnavailable
from .models import Channel, Listing

# How each kind of marketplace takes pictures. A new marketplace (eBay, Facebook Marketplace, Shopify...) only needs
# its line here and, for "auto", a set_picture() on its adapter: the lot page and the sending pick it up by themselves.
# eBay's Inventory API and Shopify's product API both take picture links, like WooCommerce.
AUTO, BY_HAND = "auto", "by_hand"
SUPPORT = {
    Channel.Kind.WOOCOMMERCE: AUTO,
    Channel.Kind.EBAY: AUTO,
    Channel.Kind.SHOPIFY: AUTO,
    Channel.Kind.BRICKLINK: BY_HAND,
    Channel.Kind.BRICKOWL: BY_HAND,
    Channel.Kind.BRICKSCOUT: BY_HAND,
    Channel.Kind.BOLCOM: BY_HAND,
}
AUTOMATIC = {k for k, v in SUPPORT.items() if v == AUTO}
KINDS = set(SUPPORT)


def channels():
    return Channel.objects.filter(kind__in=KINDS).order_by("name")


def targets(lot: Lot) -> list[dict]:
    """Per marketplace: ticked or not, automatic or by hand, and where it stands."""
    main = lot_photos.main(lot)
    listings = {l.channel_id: l for l in lot.listings.all()}
    rows = []
    for ch in channels():
        auto = ch.kind in AUTOMATIC
        chosen = ch.pk in (lot.photo_channels or [])
        listing = listings.get(ch.pk)
        if not chosen:
            state, tone = "Not sent", ""
        elif not main and auto:
            state, tone = "Keeps the catalogue picture (no own main picture chosen)", ""
        elif not main and not lot.photos.exists():
            state, tone = "No own pictures yet", ""
        elif auto:
            if listing and listing.photo_error:
                state, tone = f"Failed: {listing.photo_error}", "warn"
            elif listing and listing.photo_sent == main.token:
                state, tone = "Sent", "ok"
            elif lot.managed_by != Lot.ManagedBy.OWN:
                state, tone = "Waits until BeSync manages this lot (switch-over)", ""
            elif ch.mode != Channel.Mode.LIVE:
                state, tone = f"Waits: {ch.name} is in {ch.get_mode_display().lower()} mode", ""
            elif not (listing and listing.external_id):
                state, tone = "Waits until the lot is on this marketplace", ""
            else:
                state, tone = "Goes out within 5 minutes", ""
        else:
            done = ch.pk in (lot.photo_done or [])
            state, tone = ("Uploaded by hand", "ok") if done else ("To upload by hand", "warn")
        rows.append({"channel": ch, "chosen": chosen, "auto": auto, "state": state, "tone": tone,
                     "done": ch.pk in (lot.photo_done or [])})
    return rows


def push_pending(channel: Channel, adapter, *, limit: int = 100) -> dict:
    """Send main pictures that changed since the last send. Returns counts for the job log."""
    out = {"sent": 0, "failed": 0, "waiting": 0}
    if channel.kind not in AUTOMATIC or channel.mode != Channel.Mode.LIVE or adapter is None:
        return out
    lots = Lot.objects.filter(photo_channels__contains=[channel.pk], managed_by=Lot.ManagedBy.OWN,
                              main_photo__isnull=False)
    done = 0
    for lot in lots:
        if done >= limit:
            break
        main = lot_photos.main(lot)
        listing = Listing.objects.filter(lot=lot, channel=channel).exclude(external_id="").first()
        if not main or not listing:
            out["waiting"] += 1
            continue
        if listing.photo_sent == main.token:
            continue
        done += 1
        try:
            adapter.set_picture(listing.external_id, lot_photos.public_url(main), alt=lot.item.name)
        except NotImplementedError:  # marketplace connected before its picture sending was built
            out["waiting"] += 1
            break
        except ChannelUnavailable:
            out["waiting"] += 1
            break  # platform down: try again next run
        except ChannelError as exc:
            listing.photo_error = str(exc)[:300]
            listing.save(update_fields=["photo_error", "updated_at"])
            out["failed"] += 1
            continue
        listing.photo_sent, listing.photo_error = main.token, ""
        listing.save(update_fields=["photo_sent", "photo_error", "updated_at"])
        out["sent"] += 1
    return out
