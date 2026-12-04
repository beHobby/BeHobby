"""Bring orders from every channel into SalesOrder, idempotently.

* An order is found again by (channel, platform order number); re-importing only
  updates its status and payment date, lines are never rewritten.
* Amounts stay in the order's currency, with the ECB rate to EUR on the payment day
  (order day while unpaid). A missing rate is flagged and filled in on a later run.
* Stock is only taken (FIFO, with cost per batch) when the channel is live and the lot is
  managed by the new system. In shadow mode orders are recorded but Bricqer keeps
  handling the stock. A cancelled order puts the units back into the same batches.
* When a platform is down, the import stops for that channel and keeps its cursor, so the
  next run picks up where it left off.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.channels.adapters import ChannelAdapter, RemoteOrder
from apps.channels.adapters.base import RemoteAddress
from apps.channels.matching import LotMatcher
from apps.channels.models import Channel
from apps.core.fx import rate_on
from apps.core.models import Country, JobRun
from apps.inventory.models import Lot
from apps.inventory.services import Consumption, InsufficientStock, consume_fifo, return_to_batches

from .models import PICKUP_WORDS, Address, Customer, OrderLine, OrderLineCost, OrderMessage, SalesOrder

CURSOR_OVERLAP = timedelta(minutes=10)
TAKES_STOCK = {SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED,
               SalesOrder.Status.SHIPPED, SalesOrder.Status.COMPLETED}


@dataclass
class OrderImportResult:
    channel: str
    fetched: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    stock_taken_lines: int = 0
    stock_returned_orders: int = 0
    flagged: list = field(default_factory=list)

    def as_lines(self) -> list[str]:
        lines = [
            f"Channel:           {self.channel}",
            f"Orders fetched:    {self.fetched:,}",
            f"New:               {self.created:,}",
            f"Updated:           {self.updated:,}",
            f"Unchanged:         {self.unchanged:,}",
            f"Lines taken from stock: {self.stock_taken_lines:,}",
            f"Orders put back in stock: {self.stock_returned_orders:,}",
        ]
        for ref, flags in self.flagged:
            lines.append(f"  check order {ref}: {', '.join(flags)}")
        return lines


def _address(a: RemoteAddress | None) -> Address | None:
    if a is None or not a.country_code:
        return None
    country, _ = Country.objects.get_or_create(code=a.country_code.upper()[:2], defaults={"name": a.country_code})
    return Address.objects.create(
        name=a.name[:200] or "-", company=a.company[:200], line1=a.line1[:200], line2=a.line2[:200],
        postal_code=a.postal_code[:20], city=a.city[:100], region=a.region[:100], country=country,
        phone=a.phone[:40],
    )


def _customer(channel: Channel, r: RemoteOrder) -> Customer | None:
    customer = None
    if r.buyer_username:
        customer = Customer.objects.filter(**{f"channel_usernames__{channel.kind}": r.buyer_username}).first()
    if customer is None and r.buyer_email:
        customer = Customer.objects.filter(email__iexact=r.buyer_email).first()
    if customer is None:
        if not (r.buyer_name or r.buyer_email or r.buyer_username):
            return None
        customer = Customer.objects.create(
            email=r.buyer_email, name=(r.buyer_name or r.buyer_username or r.buyer_email)[:200]
        )
    if r.buyer_username and customer.channel_usernames.get(channel.kind) != r.buyer_username:
        customer.channel_usernames[channel.kind] = r.buyer_username
        customer.save(update_fields=["channel_usernames", "updated_at"])
    return customer


def _next_number() -> int:
    return (SalesOrder.objects.aggregate(m=Max("number"))["m"] or 0) + 1


def _fx(order: SalesOrder, flags: list):
    on = (order.paid_at or order.ordered_at).date()
    rate = rate_on(order.currency, on)
    if rate is None:
        if "fx_rate_missing" not in flags:
            flags.append("fx_rate_missing")
    else:
        order.fx_rate = rate
        if "fx_rate_missing" in flags:
            flags.remove("fx_rate_missing")


def _takes_stock(channel: Channel, lot: Lot | None) -> bool:
    return channel.mode == Channel.Mode.LIVE and lot is not None and lot.managed_by == Lot.ManagedBy.OWN


def _consume(order: SalesOrder, line: OrderLine, flags: list) -> bool:
    try:
        taken = consume_fifo(line.lot, line.quantity, reference=f"order:{order.number}")
    except InsufficientStock:
        if "short_stock" not in flags:
            flags.append("short_stock")
        return False
    OrderLineCost.objects.bulk_create(
        [OrderLineCost(order_line=line, batch=c.batch, quantity=c.quantity, unit_cost=c.unit_cost) for c in taken]
    )
    return True


def _put_back(order: SalesOrder) -> bool:
    returned = False
    for line in order.lines.select_related("lot").prefetch_related("costs__batch"):
        costs = list(line.costs.all())
        if not costs:
            continue
        return_to_batches(
            line.lot, [Consumption(batch=c.batch, quantity=c.quantity, unit_cost=c.unit_cost) for c in costs],
            reference=f"order:{order.number}:cancel",
        )
        line.costs.all().delete()
        returned = True
    return returned


NOT_IN_STOCK = "Item not in stock"
PRE_ORDER = "Pre-order"


def _remote(rl) -> dict:
    return {"external_lot_id": rl.external_lot_id, "item_type": rl.item_type, "number": rl.number,
            "color_id": rl.color_id, "condition": rl.condition, "completeness": rl.completeness, "sku": rl.sku}


def _relink_lines(order: SalesOrder, r: RemoteOrder | None, matcher: LotMatcher) -> bool:
    """Lines that had no lot (e.g. a pre-ordered set not in stock yet) are matched again; others stay as they are.

    Uses the platform's data from this import when given, else what was stored on the line.
    """
    linked = False
    lines = list(order.lines.order_by("id"))
    if r is not None and len(lines) == len(r.lines):
        for line, rl in zip(lines, r.lines):
            if not line.remote:
                line.remote = _remote(rl)
                line.save(update_fields=["remote"])
    for line in lines:
        rd = line.remote or {}
        if line.lot_id is None and (rd.get("number") or rd.get("external_lot_id")):
            lot_id, _how = matcher.match(rd.get("external_lot_id") or "", rd.get("item_type"), rd.get("number"),
                                         rd.get("color_id"), rd.get("condition") or "U", rd.get("completeness") or "")
            if lot_id is not None:
                line.lot_id = lot_id
                line.save(update_fields=["lot"])
                linked = True
    return linked


AMOUNTS = ["subtotal", "shipping", "insurance", "surcharge", "discount", "vat_amount", "grand_total"]


def _sync_notes(order: SalesOrder, r: RemoteOrder) -> bool:
    """The buyer's note, the platform remarks and the platform messages (new ones are added, none removed)."""
    changed = False
    for f in ("buyer_note", "seller_remarks"):
        value = (getattr(r, f, "") or "").strip()
        if value and getattr(order, f) != value:
            setattr(order, f, value)
            changed = True
    if r.messages and order.pk:
        known = {(m.at, m.subject, m.body) for m in order.messages.exclude(kind=OrderMessage.Kind.INTERNAL)}
        buyer = (r.buyer_username or "").lower()
        for m in r.messages:
            at = _parse_time(m.get("sent_at")) or order.ordered_at
            subject, body = (m.get("subject") or "")[:300], m.get("body") or ""
            if (at, subject, body) in known or not (subject or body):
                continue
            who = m.get("from") or ""
            OrderMessage.objects.create(
                order=order, at=at, subject=subject, body=body, author=who[:100],
                kind=OrderMessage.Kind.FEEDBACK if m.get("feedback") else
                OrderMessage.Kind.BUYER if buyer and who.lower() == buyer else OrderMessage.Kind.SELLER)
            known.add((at, subject, body))
            changed = True
    return changed


def _parse_time(value):
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if timezone.is_aware(when) else timezone.make_aware(when)


BUYER_ADDRESS_ONLY = ("bricklink", "brickowl")


def split_buyer_address(order: SalesOrder) -> bool:
    """BrickLink / BrickOwl: their one address is the billing address; for a pick-up point the shipping
    address stays empty until we know the point. For orders imported before this rule."""
    if order.channel.kind not in BUYER_ADDRESS_ONLY or order.billing_address_id or not order.shipping_address_id:
        return False
    order.billing_address_id = order.shipping_address_id
    if order.is_pickup and not order.pickup_point_id:
        order.shipping_address_id = None
    return True


def _sync_payments(order: SalesOrder, r: RemoteOrder) -> bool:
    """Record what the platform says is paid. An order can be paid in parts (a batch added and paid later,
    or several payment methods): when the platform reports it paid and the total grew, the difference is
    recorded as a new payment on the latest payment date."""
    from .models import Payment

    if not r.paid_at or not order.pk:
        return False
    paid = sum((p.amount for p in order.payments.all()), 0)
    due = (r.grand_total or 0) - paid
    if due <= 0:
        return False
    Payment.objects.create(order=order, provider=order.channel.kind[:20], method=(r.payment_method or "")[:30],
                           provider_ref=r.ref[:100], currency=order.currency, amount=due, paid_at=r.paid_at)
    return True


def _add_new_batches(order: SalesOrder, r: RemoteOrder, matcher: LotMatcher, flags: list) -> bool:
    """The buyer added a batch on the platform: create its lines (earlier lines are never rewritten)."""
    lines = list(order.lines.order_by("id"))
    imported = [l for l in lines if not (l.remote or {}).get("added_by")]  # not the ones added by hand
    if len(imported) >= len(r.lines):
        # Same lines as before (orders imported before batches were kept): just set their batch numbers.
        for line, rl in zip(imported, r.lines):
            if line.batch != rl.batch:
                line.batch = rl.batch
                line.save(update_fields=["batch"])
        return False
    known = {l.batch for l in imported}
    new = r.lines[len(imported):] if all(rl.batch not in known for rl in r.lines[len(imported):]) else []
    for rl in new:
        lot_id, _how = matcher.match(rl.external_lot_id, rl.item_type, rl.number, rl.color_id, rl.condition,
                                     rl.completeness)
        if lot_id is None and "unmatched_lines" not in flags:
            flags.append("unmatched_lines")
        OrderLine.objects.create(order=order, lot_id=lot_id, quantity=rl.quantity, unit_price=rl.unit_price,
                                 remote=_remote(rl), batch=rl.batch,
                                 description=rl.description or f"{rl.item_type or ''}{rl.number or rl.sku}")
    return bool(new)


def relink_order(order: SalesOrder) -> int:
    """Match lines without a lot again (button on the order page). Returns how many lines are linked now."""
    before = order.lines.filter(lot__isnull=False).count()
    _relink_lines(order, None, LotMatcher(order.channel))
    flags = list(order.risk_flags)
    if "unmatched_lines" in flags and not order.lines.filter(lot__isnull=True).exists():
        flags.remove("unmatched_lines")
        order.risk_flags = flags
        if order.hold_reason == NOT_IN_STOCK:
            order.hold_reason = ""
        order.save(update_fields=["risk_flags", "hold_reason", "updated_at"])
    return order.lines.filter(lot__isnull=False).count() - before

# Order of the steps; an import never moves an order back (e.g. packed here, still "processing" on the shop).
FLOW = [SalesOrder.Status.AWAITING_PAYMENT, SalesOrder.Status.TO_PICK, SalesOrder.Status.PACKED,
        SalesOrder.Status.SHIPPED, SalesOrder.Status.COMPLETED]


def _remote_status(r: RemoteOrder) -> str:
    """A payment date means paid, whatever the platform calls the status (e.g. a pre-order plugin's own)."""
    if r.status == SalesOrder.Status.AWAITING_PAYMENT and r.paid_at:
        return SalesOrder.Status.TO_PICK
    return r.status


def _merged_status(local: str, remote: str) -> str:
    if remote == SalesOrder.Status.CANCELLED or local not in FLOW or remote not in FLOW:
        return remote
    return max(local, remote, key=FLOW.index)


HISTORY_OPEN_AFTER = timedelta(days=60)  # history import: older orders still "open" on the platform go to the archive


@transaction.atomic
def _upsert(channel: Channel, r: RemoteOrder, matcher: LotMatcher, result: OrderImportResult, history: bool = False):
    """history: an old order from before BeSync (history import): recorded as it is, never takes stock, and
    goes to the archive when it is still open on the platform after HISTORY_OPEN_AFTER."""
    remote_status = _remote_status(r)
    order = SalesOrder.objects.select_for_update().filter(channel=channel, channel_order_ref=r.ref).first()
    if order is not None and remote_status == SalesOrder.Status.PURGED:
        # BrickLink purges an order's details ~6 months after the sale: keep everything we already have
        # (lines, costs, addresses, payments, messages, amounts) and only note the new status.
        if order.status != SalesOrder.Status.PURGED:
            order.status = SalesOrder.Status.PURGED
            order.save(update_fields=["status", "updated_at"])
            result.updated += 1
        else:
            result.unchanged += 1
        return
    if order is not None:
        flags = list(order.risk_flags)
        new_status = _merged_status(order.status, remote_status)
        changed = order.status != new_status or order.paid_at != r.paid_at
        was_cancelled = order.status == SalesOrder.Status.CANCELLED
        if r.payment_method and not order.payment_method:
            order.payment_method = r.payment_method[:100]
            changed = True
        for f in AMOUNTS:
            if getattr(r, f, None) is not None and getattr(order, f) != getattr(r, f):
                setattr(order, f, getattr(r, f))  # e.g. a batch added: the platform's totals grow
                changed = True
        if split_buyer_address(order):
            changed = True
        if _sync_notes(order, r):
            changed = True
        if _add_new_batches(order, r, matcher, flags):
            changed = True
        if _relink_lines(order, r, matcher):
            changed = True
        becomes_paid = order.status == SalesOrder.Status.AWAITING_PAYMENT and new_status == SalesOrder.Status.TO_PICK
        if r.hold_reason and not order.hold_reason and becomes_paid:
            order.hold_reason, order.hold_until = r.hold_reason[:200], r.hold_until  # just became a paid pre-order
            changed = True
        elif order.hold_reason == PRE_ORDER and r.hold_released:
            order.hold_reason, order.hold_until = "", None  # released on the shop: stock is in
            changed = True
        elif order.hold_reason == PRE_ORDER and r.hold_until and order.hold_until != r.hold_until:
            order.hold_until = r.hold_until
            changed = True
        if "unmatched_lines" in flags and not order.lines.filter(lot__isnull=True).exists():
            flags.remove("unmatched_lines")
        if order.hold_reason == NOT_IN_STOCK and "unmatched_lines" not in flags:
            order.hold_reason = ""  # every item is now matched to a lot
            changed = True
        if not order.hold_reason and "unmatched_lines" in flags and becomes_paid:
            order.hold_reason = NOT_IN_STOCK
            changed = True
        order.status, order.paid_at = new_status, r.paid_at
        if _sync_payments(order, r):
            changed = True
        if "fx_rate_missing" in flags or changed:
            _fx(order, flags)
        if new_status == SalesOrder.Status.CANCELLED and not was_cancelled and _put_back(order):
            result.stock_returned_orders += 1
        if changed or flags != order.risk_flags:
            order.risk_flags = flags
            order.save()
            result.updated += 1
        else:
            result.unchanged += 1
        return

    flags: list = []
    shipping = _address(r.shipping_address)
    billing = _address(r.billing_address) if r.billing_address else None
    if channel.kind in BUYER_ADDRESS_ONLY and not billing:
        billing = shipping  # BrickLink / BrickOwl give one address: the buyer's
        if any(w in r.shipping_method.lower() for w in PICKUP_WORDS):
            shipping = None  # the pick-up point is filled in once the buyer has told us which one
    order = SalesOrder(
        number=_next_number(), channel=channel, channel_order_ref=r.ref, customer=_customer(channel, r),
        ordered_at=r.ordered_at or timezone.now(), paid_at=r.paid_at, status=remote_status,
        hold_reason=r.hold_reason[:200], hold_until=r.hold_until,
        shipping_address=shipping, billing_address=billing, shipping_method=r.shipping_method[:200],
        payment_method=(r.payment_method or "")[:100],
        currency=r.currency or channel.currency, subtotal=r.subtotal, shipping=r.shipping, insurance=r.insurance,
        surcharge=r.surcharge, discount=r.discount, vat_amount=r.vat_amount, grand_total=r.grand_total,
        channel_fee=r.channel_fee,
    )
    _fx(order, flags)
    order.save()
    if _sync_notes(order, r):
        order.save(update_fields=["buyer_note", "seller_remarks"])

    lots = {}
    for rl in r.lines:
        lot_id, _how = matcher.match(rl.external_lot_id, rl.item_type, rl.number, rl.color_id, rl.condition,
                                     rl.completeness)
        if lot_id is None and "unmatched_lines" not in flags:
            flags.append("unmatched_lines")
        if lot_id is not None and lot_id not in lots:
            lots[lot_id] = Lot.objects.get(pk=lot_id)
        line = OrderLine.objects.create(
            order=order, lot=lots.get(lot_id), quantity=rl.quantity, unit_price=rl.unit_price, remote=_remote(rl),
            batch=rl.batch,
            description=rl.description or f"{rl.item_type or ''}{rl.number or rl.sku}",
        )
        if (not history and remote_status in TAKES_STOCK and _takes_stock(channel, line.lot)
                and _consume(order, line, flags)):
            result.stock_taken_lines += 1

    _sync_payments(order, r)
    if history and remote_status in FLOW[:3] and order.ordered_at < timezone.now() - HISTORY_OPEN_AFTER:
        order.status = SalesOrder.Status.COMPLETED  # never closed on the platform, but long done
        order.save(update_fields=["status", "updated_at"])
    if flags:
        order.risk_flags = flags
        if "unmatched_lines" in flags and remote_status == SalesOrder.Status.TO_PICK and not order.hold_reason:
            order.hold_reason = NOT_IN_STOCK  # paid, but an item isn't in our stock (e.g. a pre-order set)
        order.save(update_fields=["risk_flags", "hold_reason", "updated_at"])
        result.flagged.append((r.ref, flags))
    result.created += 1


def import_orders(channel: Channel, adapter: ChannelAdapter) -> OrderImportResult:
    """Fetch new and changed orders since the channel's cursor and record them."""
    result = OrderImportResult(channel=channel.name)
    since = datetime.fromisoformat(channel.order_cursor) if channel.order_cursor else None
    started = timezone.now()
    job = JobRun.objects.create(name=f"order_import:{channel.name}")
    try:
        remote = adapter.fetch_orders(since)  # raises ChannelUnavailable when down: cursor stays put
        result.fetched = len(remote)
        matcher = LotMatcher(channel)
        for r in sorted(remote, key=lambda o: o.ordered_at or started):
            _upsert(channel, r, matcher, result)
    except Exception as exc:
        job.status, job.error, job.finished_at = JobRun.Status.FAILED, str(exc)[:5000], timezone.now()
        job.save()
        raise
    channel.order_cursor = (started - CURSOR_OVERLAP).isoformat()
    channel.save(update_fields=["order_cursor", "updated_at"])
    job.status, job.finished_at = JobRun.Status.OK, timezone.now()
    job.summary = {k: v for k, v in result.__dict__.items() if k != "flagged"} | {"flagged": result.flagged[:200]}
    job.save()
    return result


def refresh_order(order: SalesOrder, adapter: ChannelAdapter | None = None) -> OrderImportResult:
    """Read one order again from its platform (status, payment, hold, unlinked lines)."""
    from apps.channels.adapters import adapter_for

    adapter = adapter or adapter_for(order.channel)
    result = OrderImportResult(channel=order.channel.name)
    _upsert(order.channel, adapter.fetch_order(order.channel_order_ref), LotMatcher(order.channel), result)
    return result


@transaction.atomic
def cancel_order(order: SalesOrder) -> bool:
    """Cancel here and put any stock taken for it back into its batches. Returns True if stock went back."""
    returned = _put_back(order)
    order.status = SalesOrder.Status.CANCELLED
    order.hold_reason, order.hold_until = "", None
    order.save(update_fields=["status", "hold_reason", "hold_until", "updated_at"])
    order.lines.update(picked_quantity=0, short_picked=False)
    return returned


@dataclass
class HistoryResult:
    channel: str
    on_platform: int = 0
    already_here: int = 0
    imported: int = 0
    purged: int = 0
    left: int = 0
    failed: list = field(default_factory=list)

    def as_lines(self) -> list[str]:
        out = [(f"{self.channel}: {self.on_platform:,} orders on the platform, {self.already_here:,} already in "
                f"BeSync, {self.imported:,} imported now, {self.left:,} left for a next run")]
        if self.purged:
            out.append(f"  {self.purged:,} orders set to purged (BrickLink removed their details)")
        out += [f"  order {ref} not imported: {err}" for ref, err in self.failed[:20]]
        return out


def import_history(channel: Channel, adapter: ChannelAdapter, limit: int = 400) -> HistoryResult:
    """Bring in the orders from before BeSync (history import), oldest first, at most `limit` per run so the
    marketplace call budget holds; run it again (or let the nightly run do it) until nothing is left.

    Old orders never take stock or costs and send no e-mails; finished ones show under Orders › Archive."""
    from apps.channels.http import ChannelUnavailable

    result = HistoryResult(channel=channel.name)
    refs = adapter.order_refs()
    known = set(SalesOrder.objects.filter(channel=channel, channel_order_ref__in=refs)
                .values_list("channel_order_ref", flat=True))
    todo = [ref for ref in refs if ref not in known]
    # Orders that became "purged" on the platform after we imported them (earlier imports called them cancelled).
    purged = [ref for ref, s in getattr(adapter, "list_statuses", {}).items() if s == SalesOrder.Status.PURGED]
    if purged:
        result.purged = SalesOrder.objects.filter(
            channel=channel, channel_order_ref__in=purged,
            status__in=[SalesOrder.Status.CANCELLED, *FLOW[2:]]).update(status=SalesOrder.Status.PURGED)
    result.on_platform, result.already_here = len(refs), len(known)
    matcher, upserted = LotMatcher(channel), OrderImportResult(channel=channel.name)
    job = JobRun.objects.create(name=f"order_history:{channel.name}")
    for ref in todo[:limit]:
        try:
            r = adapter.fetch_history_order(ref)
        except ChannelUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad old order never stops the others
            result.failed.append((ref, str(exc)[:200]))
            continue
        _upsert(channel, r, matcher, upserted, history=True)
        result.imported += 1
    result.left = max(len(todo) - limit, 0)
    job.status, job.finished_at = JobRun.Status.OK, timezone.now()
    job.summary = {k: v for k, v in result.__dict__.items() if k != "channel"}
    job.save()
    return result
