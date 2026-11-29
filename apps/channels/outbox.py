"""Queue and send stock and price changes, push-only.

queue_lot() works out what each channel should show for a lot and queues a change only
when that differs from what was last pushed. process_outbox() sends the queue:

* shadow mode: every row is marked skipped_shadow and logged, nothing leaves the server;
* paused: nothing is sent, rows wait;
* live: rows are pushed, stock-to-zero first. When the platform is down the row stays
  pending with a growing delay, so it goes out by itself once the platform is back.

Lots still managed by Bricqer are never queued.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.models import JobRun
from apps.inventory.models import Lot

from .adapters import ChannelAdapter
from .http import ChannelError, ChannelUnavailable
from .models import Channel, Listing, SyncOutbox
from .pricing import channel_price

PRIORITY_TO_ZERO = 10
MAX_ATTEMPTS = 8


def target_for(lot: Lot, channel: Channel, quantity: int | None = None) -> tuple[int, Decimal]:
    """What a channel should show for a lot: quantity minus safety stock, price with the channel's markup."""
    qty = lot.quantity if quantity is None else quantity
    sellable = lot.is_listed and lot.status == Lot.Status.ACTIVE
    return (max(qty - channel.safety_stock, 0) if sellable else 0), channel_price(lot.price, channel)


@transaction.atomic
def queue_change(listing: Listing, quantity: int, price: Decimal) -> SyncOutbox | None:
    if listing.pushed_quantity == quantity and listing.pushed_price is not None and listing.pushed_price == price:
        SyncOutbox.objects.filter(listing=listing, status=SyncOutbox.Status.PENDING).delete()
        return None
    priority = PRIORITY_TO_ZERO if quantity == 0 else 0
    row = SyncOutbox.objects.select_for_update().filter(listing=listing, status=SyncOutbox.Status.PENDING).first()
    if row:
        row.quantity, row.price, row.priority = quantity, price, max(row.priority, priority)
        row.save(update_fields=["quantity", "price", "priority", "updated_at"])
        return row
    return SyncOutbox.objects.create(listing=listing, quantity=quantity, price=price, priority=priority)


def queue_lot(lot: Lot, channels=None) -> list[SyncOutbox]:
    """Queue what changed for one lot on every channel it should be on."""
    if lot.managed_by != Lot.ManagedBy.OWN:
        return []
    channels = channels or Channel.objects.filter(kind__in=[
        Channel.Kind.BRICKLINK, Channel.Kind.BRICKOWL, Channel.Kind.WOOCOMMERCE,
    ])
    quantity = lot.quantity
    rows = []
    for channel in channels:
        listing, _ = Listing.objects.get_or_create(lot=lot, channel=channel)
        qty, price = target_for(lot, channel, quantity)
        if not listing.external_id and qty == 0:
            continue  # never listed there and nothing to sell: nothing to do
        row = queue_change(listing, qty, price)
        if row:
            rows.append(row)
    return rows


@dataclass
class OutboxResult:
    channel: str
    sent: int = 0
    skipped_shadow: int = 0
    failed: int = 0
    postponed: int = 0
    stopped_reason: str = ""
    would_push: list = field(default_factory=list)


def _backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(2 ** attempts, 240))


def process_outbox(channel: Channel, adapter: ChannelAdapter | None, *, limit: int = 500) -> OutboxResult:
    result = OutboxResult(channel=channel.name)
    if channel.mode == Channel.Mode.PAUSED:
        result.stopped_reason = "paused"
        return result
    now = timezone.now()
    rows = list(
        SyncOutbox.objects.filter(listing__channel=channel, status=SyncOutbox.Status.PENDING)
        .exclude(next_attempt_at__gt=now)
        .select_related("listing__lot__item")
        .order_by("-priority", "created_at")[:limit]
    )
    job = JobRun.objects.create(name=f"outbox:{channel.name}")

    for row in rows:
        listing = row.listing
        if channel.mode == Channel.Mode.SHADOW:
            row.status = SyncOutbox.Status.SKIPPED_SHADOW
            row.save(update_fields=["status", "updated_at"])
            result.skipped_shadow += 1
            if len(result.would_push) < 200:
                result.would_push.append({
                    "lot_id": listing.lot_id, "external_id": listing.external_id,
                    "quantity": row.quantity, "price": f"{row.price:.4f}",
                })
            continue
        try:
            external_id = adapter.push(listing.lot, listing.external_id, row.quantity, row.price)
        except ChannelUnavailable as exc:
            # Platform down or budget used up: keep this row and the rest for later.
            row.attempts += 1
            row.next_attempt_at = timezone.now() + _backoff(row.attempts)
            row.last_error = str(exc)[:2000]
            row.save(update_fields=["attempts", "next_attempt_at", "last_error", "updated_at"])
            result.postponed += 1
            result.stopped_reason = str(exc)[:300]
            break
        except ChannelError as exc:
            row.attempts += 1
            row.last_error = str(exc)[:2000]
            if row.attempts >= MAX_ATTEMPTS:
                row.status = SyncOutbox.Status.FAILED
            else:
                row.next_attempt_at = timezone.now() + _backoff(row.attempts)
            row.save(update_fields=["attempts", "status", "next_attempt_at", "last_error", "updated_at"])
            result.failed += 1
            continue
        with transaction.atomic():
            listing.external_id = external_id
            listing.pushed_quantity, listing.pushed_price, listing.pushed_at = row.quantity, row.price, timezone.now()
            listing.save(update_fields=["external_id", "pushed_quantity", "pushed_price", "pushed_at", "updated_at"])
            row.status = SyncOutbox.Status.SENT
            row.save(update_fields=["status", "updated_at"])
        result.sent += 1

    job.status, job.finished_at = JobRun.Status.OK, timezone.now()
    job.summary = {k: v for k, v in result.__dict__.items()}
    job.save()
    return result
