"""Counter Desk: sell over the counter, at a fair or from a tablet (Yves 5 Dec, like Bricqer's Storefront).

The basket reserves nothing (Yves 5 Dec): Create order checks every line is still in stock, takes the units
FIFO (cost booked per batch like any order), records the payment and queues the new quantities for the
marketplaces. The till then starts again on a walk-in customer with Pick up."""

from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.catalog.models import CatalogItem
from apps.channels.models import Channel
from apps.channels.outbox import queue_lot
from apps.channels.pricing import channel_price
from apps.core import vat
from apps.inventory.models import Lot
from apps.inventory.services import consume_fifo

from .models import CounterBasket, CounterLine, OrderLine, OrderLineCost, Payment, SalesOrder
from .order_import import _next_number, _takes_stock

CHANNEL_NAME = "Counter Desk"
PAYMENT_METHODS = [("cash", "Cash"), ("card", "Card"), ("qr", "QR / bank app"), ("transfer", "Bank transfer")]
WALK_IN = "Walk-in customer"
PICK_UP = "Pick up"


class CounterError(Exception):
    pass


def channel() -> Channel:
    """The Counter Desk channel: its % in Settings › Marketplace pricing sets the counter price."""
    ch, _ = Channel.objects.get_or_create(name=CHANNEL_NAME,
                                          defaults={"kind": Channel.Kind.MANUAL, "mode": Channel.Mode.LIVE})
    return ch


def basket_for(user) -> CounterBasket:
    basket, _ = CounterBasket.objects.get_or_create(user=user)
    return basket


def counter_price(lot: Lot) -> Decimal:
    return channel_price(lot.price, channel())


def find_lots(text: str, limit: int = 40):
    """Lots in stock matching the search: same words as the stock list, or an EAN / set barcode."""
    text = (text or "").strip()
    if not text:
        return []
    from apps.inventory.browse import _search

    qs = Lot.objects.filter(status=Lot.Status.ACTIVE, for_part_out=False, batches__quantity_remaining__gt=0)
    if text.isdigit() and len(text) >= 8:  # a barcode (EAN-13, UPC)
        items = CatalogItem.objects.filter(ean=text)
        if items.exists():
            qs = qs.filter(item__in=items)
        else:
            qs = _search(qs, text)
    else:
        qs = _search(qs, text)
    return list(qs.distinct().select_related("item", "color").prefetch_related("locations")[:limit])


def add(basket: CounterBasket, lot: Lot, quantity: int = 1, price: Decimal | None = None,
        comment: str = "") -> CounterLine:
    """Same lot, same price and no new comment: the quantity goes up; otherwise a line of its own."""
    price = counter_price(lot) if price is None else price
    line = basket.lines.filter(lot=lot, unit_price=price).first() if not comment else None
    if line:
        line.quantity += quantity
        line.save(update_fields=["quantity"])
        return line
    return CounterLine.objects.create(basket=basket, lot=lot, quantity=quantity, unit_price=price,
                                      comment=comment[:200])


# Most used first (Yves, 6 Dec): the type list and the "Item number" sort go Parts, Minifigs, Instructions, Sets, Gear, Books.
TYPE_ORDER = ["P", "M", "I", "S", "G", "B", "O", "C"]

SORTS = [("item", "Item number"), ("name", "Name"), ("price", "Price"), ("qty", "Quantity"), ("new", "Newest")]
TILES_PER_PAGE = 30


def browse(get):
    """Add from inventory (like Bricqer's Storefront picker): lots in stock as picture tiles, with the stock list's
    filters (type, colour, category, condition, keyword) and a sort. A barcode in the keyword box finds its set."""
    from dataclasses import replace

    from apps.inventory import browse as stock

    f = stock.Filters.from_request(get)
    f = replace(f, stock="in", listed="", sort=f.sort if f.sort in dict(SORTS) else "item",
                dir=f.dir or ("desc" if f.sort in ("qty", "new") else ""))
    if f.q.isdigit() and len(f.q) >= 8 and CatalogItem.objects.filter(ean=f.q).exists():
        qs = stock.lots(replace(f, q="")).filter(item__ean=f.q)
    else:
        qs = stock.lots(f)
    qs = qs.exclude(for_part_out=True).filter(status=Lot.Status.ACTIVE)
    if f.sort == "item":
        from django.db.models import Case, IntegerField, Value, When
        rank = Case(*[When(item__item_type=t, then=Value(i)) for i, t in enumerate(TYPE_ORDER)],
                    default=Value(len(TYPE_ORDER)), output_field=IntegerField())
        desc = f.dir == "desc"
        qs = qs.annotate(type_rank=rank).order_by(*(("-type_rank", "-item__number") if desc else ("type_rank", "item__number")),
                                                    "color__name", "pk")
    return f, qs


def ink_on(rgb: str) -> str:
    """Black or white text on a colour pill, whichever reads better."""
    try:
        r, g, b = (int(rgb[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, TypeError):
        return "#1A1A22"
    return "#1A1A22" if (r * 299 + g * 587 + b * 114) / 1000 > 140 else "#fff"


@dataclass
class Totals:
    pieces: int
    total: Decimal  # incl. VAT
    excl: Decimal
    cost: Decimal | None  # FIFO cost of what would be sold, excl. VAT; None = some cost unknown
    profit: Decimal | None


def fifo_cost(lot: Lot, quantity: int) -> Decimal | None:
    """What `quantity` units would cost if sold now (oldest batches first), without taking them."""
    left, cost = quantity, Decimal(0)
    for b in lot.batches.filter(quantity_remaining__gt=0).order_by("received_at", "id"):
        take = min(left, b.quantity_remaining)
        if b.unit_cost is None:
            return None
        cost += take * b.unit_cost
        left -= take
        if not left:
            break
    return cost if not left else None


def totals(lines) -> Totals:
    total = sum((l.line_total for l in lines), Decimal(0))
    excl = (total / vat.factor()).quantize(Decimal("0.01"))
    costs = [fifo_cost(l.lot, l.quantity) for l in lines]
    cost = None if any(c is None for c in costs) else sum(costs, Decimal(0))
    return Totals(pieces=sum(l.quantity for l in lines), total=total, excl=excl, cost=cost,
                  profit=None if cost is None or not lines else excl - cost)


def short_lines(lines) -> list[tuple]:
    """(line, in stock) for lines asking more than the lot holds now (e.g. sold online meanwhile)."""
    return [(l, l.lot.quantity) for l in lines if l.quantity > l.lot.quantity]


@transaction.atomic
def create_order(basket: CounterBasket, *, payment_method: str, user=None) -> SalesOrder:
    lines = list(basket.lines.select_related("lot", "lot__item").select_for_update(of=("self",)))
    if not lines:
        raise CounterError("The basket is empty")
    short = short_lines(lines)
    if short:
        raise CounterError("Not enough in stock any more: " + ", ".join(
            f"{l.lot.item.label} ({have} left, {l.quantity} in the basket)" for l, have in short))
    ch = channel()
    now = timezone.now()
    total = sum((l.line_total for l in lines), Decimal(0))
    order = SalesOrder.objects.create(
        number=_next_number(), channel=ch, customer=basket.customer, ordered_at=now, paid_at=now,
        status=SalesOrder.Status.COMPLETED, shipping_method=PICK_UP,
        payment_method=dict(PAYMENT_METHODS).get(payment_method, payment_method), currency="EUR", subtotal=total,
        grand_total=total, vat_amount=(total - total / vat.factor()).quantize(Decimal("0.01")))
    touched = []
    for l in lines:
        name = str(l.lot.item.name) + (f" · {l.comment}" if l.comment else "")
        line = OrderLine.objects.create(order=order, lot=l.lot, description=name[:300],
                                        quantity=l.quantity, unit_price=l.unit_price, vat_rate=vat.rate(),
                                        picked_quantity=l.quantity)
        if _takes_stock(ch, l.lot):
            taken = consume_fifo(l.lot, l.quantity, reference=f"order:{order.number}", user=user)
            OrderLineCost.objects.bulk_create([OrderLineCost(order_line=line, batch=c.batch, quantity=c.quantity,
                                                             unit_cost=c.unit_cost) for c in taken])
            touched.append(l.lot)
    Payment.objects.create(order=order, provider="counter", method=payment_method, amount=total, paid_at=now)
    basket.lines.all().delete()
    basket.customer = None
    basket.save(update_fields=["customer", "updated_at"])
    for lot in touched:
        transaction.on_commit(lambda lot=lot: queue_lot(lot))
    return order
