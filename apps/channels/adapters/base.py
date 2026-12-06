"""What every channel adapter offers, in our own terms.

Adapters translate each platform's API into RemoteLot and RemoteOrder. Nothing outside
the adapters knows a platform's field names. Item numbers, item types and colour ids are
always BrickLink's: adapters for other platforms map them on the way in and out.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from apps.channels.http import Transport
from apps.channels.models import Channel


@dataclass
class RemoteLot:
    external_id: str  # the platform's lot / inventory / variation id
    item_type: str | None  # ItemType value (S, P, M...), None when the platform item is unmapped
    number: str | None  # BrickLink item number
    color_id: int | None  # BrickLink colour id
    condition: str  # N or U
    completeness: str  # "", C, B or S
    quantity: int
    price: Decimal  # in the channel currency
    remote_item_id: str = ""  # BOID, Woo product id...
    sku: str = ""
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class RemoteOrderLine:
    external_lot_id: str
    item_type: str | None
    number: str | None
    color_id: int | None
    condition: str
    quantity: int
    unit_price: Decimal  # in the order currency
    description: str = ""
    completeness: str = ""
    sku: str = ""
    batch: int = 1  # BrickLink: a buyer can add a second batch to an order


@dataclass
class RemoteAddress:
    name: str
    line1: str
    postal_code: str
    city: str
    country_code: str
    line2: str = ""
    region: str = ""
    company: str = ""
    phone: str = ""


@dataclass
class RemoteOrder:
    ref: str  # the platform's order number
    ordered_at: datetime
    status: str  # our SalesOrder.Status value
    currency: str
    subtotal: Decimal
    shipping: Decimal
    grand_total: Decimal
    buyer_name: str
    buyer_email: str = ""
    buyer_username: str = ""
    paid_at: datetime | None = None
    insurance: Decimal = Decimal("0")
    surcharge: Decimal = Decimal("0")
    discount: Decimal = Decimal("0")
    vat_amount: Decimal = Decimal("0")
    channel_fee: Decimal = Decimal("0")
    shipping_method: str = ""
    payment_method: str = ""
    shipping_address: RemoteAddress | None = None
    billing_address: RemoteAddress | None = None
    lines: list[RemoteOrderLine] = field(default_factory=list)
    hold_reason: str = ""  # e.g. "Pre-order": imported paid but not to be picked yet
    hold_until: date | None = None  # expected date, when the platform gives one
    hold_released: bool = False  # the platform says the held order may now be picked
    buyer_note: str = ""  # what the buyer wrote with the order (packing wishes…)
    seller_remarks: str = ""  # the platform's own remarks field (BrickLink "remarks")
    messages: list[dict] | None = None  # [{"from", "subject", "body", "sent_at"}]; None = not fetched
    raw: dict = field(default_factory=dict, repr=False)


class ChannelAdapter:
    service = ""

    def __init__(self, channel: Channel, session=None):
        self.channel = channel
        self.transport = Transport(channel, self.service, session=session)

    def fetch_inventory(self) -> list[RemoteLot]:
        raise NotImplementedError

    def set_picture(self, external_id: str, url: str, alt: str = "") -> None:
        """Put the lot's own main picture (a public link the platform downloads) on its listing.
        Only for platforms whose API takes pictures (apps/channels/photos.py SUPPORT)."""
        raise NotImplementedError

    def fetch_order(self, ref: str) -> RemoteOrder:
        """One order by the platform's order number (for "Pull changes" on the order page)."""
        raise NotImplementedError

    def fetch_orders(self, since: datetime | None) -> list[RemoteOrder]:
        """Orders created or changed since `since` (all recent orders when None)."""
        raise NotImplementedError

    def order_refs(self) -> list[str]:
        """Every order number the platform still has, oldest first, also finished and filed ones (history import)."""
        raise NotImplementedError

    def fetch_history_order(self, ref: str) -> RemoteOrder:
        """One old order for the history import: as fetch_order, but skipping what history doesn't need."""
        return self.fetch_order(ref)

    def push(self, lot, external_id: str, quantity: int, price: Decimal) -> str:
        """Set the absolute quantity and price of one lot on the platform.

        external_id "" means the lot is not listed there yet and is created. quantity 0
        takes it off sale. Returns the external id to remember ("" once removed).
        Never called in shadow mode.
        """
        raise NotImplementedError


def dec(value, default="0") -> Decimal:
    if value in (None, ""):
        return Decimal(default)
    return Decimal(str(value))
