"""BrickOwl API v1 (key in every request).

Docs: https://www.brickowl.com/api_docs
BrickOwl has its own item ids (BOIDs, colour included for parts) and colour ids. We map
them to BrickLink numbers through CatalogExternalId / ColorExternalId (filled from the
Rebrickable dumps and BrickOwl's catalog lookup); a lot that does not map yet is still
returned, with item_type None, so the comparison report can list it.

BrickOwl documents request parameters but not its answers, so response field names here
are best guesses; `manage.py probe_channel BrickOwl` prints the real ones (names only) to
confirm them before anything is ever pushed. Rate limit: 600 requests a minute.
"""

from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

from apps.catalog.models import CatalogExternalId, ColorExternalId
from apps.channels.credentials import channel_secret
from apps.channels.http import ChannelError
from apps.sales.models import SalesOrder

from .base import ChannelAdapter, RemoteAddress, RemoteLot, RemoteOrder, RemoteOrderLine, dec

BASE_URL = "https://api.brickowl.com/v1"
ORDER_LIST_LIMIT = 5000

# BrickOwl condition codes -> (condition, completeness)
CONDITION_MAP = {
    "new": ("N", ""), "news": ("N", "S"), "newc": ("N", "C"), "newi": ("N", "B"),
    "usedc": ("U", "C"), "usedi": ("U", "B"), "usedn": ("U", ""), "usedg": ("U", ""), "useda": ("U", ""),
    "other": ("U", ""),
}

STATUS_MAP = {
    "pending": SalesOrder.Status.AWAITING_PAYMENT,
    "payment submitted": SalesOrder.Status.AWAITING_PAYMENT,
    "on hold": SalesOrder.Status.AWAITING_PAYMENT,
    "payment received": SalesOrder.Status.TO_PICK,
    "processing": SalesOrder.Status.TO_PICK,
    "processed": SalesOrder.Status.PACKED,
    "shipped": SalesOrder.Status.SHIPPED,
    "received": SalesOrder.Status.COMPLETED,
    "cancelled": SalesOrder.Status.CANCELLED,
}


def bo_condition(condition: str, completeness: str) -> str:
    if condition == "N":
        return {"S": "news", "C": "newc", "B": "newi"}.get(completeness, "new")
    return {"C": "usedc", "B": "usedi"}.get(completeness, "usedg")


def _when(value) -> datetime | None:
    if value in (None, "", 0, "0"):
        return None
    if str(value).isdigit():
        return datetime.fromtimestamp(int(value), tz=dt_timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


class BrickOwlAdapter(ChannelAdapter):
    service = "brickowl"

    def __init__(self, channel, session=None):
        super().__init__(channel, session=session)
        self.base_url = (channel.base_url or BASE_URL).rstrip("/")
        self._key = None
        self._items = None
        self._colors = None

    @property
    def key(self) -> str:
        if self._key is None:
            self._key = channel_secret(self.channel.credentials_ref or "BRICKOWL", "api_key")
        return self._key

    def _get(self, path: str, **params):
        response = self.transport.request(
            "GET", self.base_url + path, params={"key": self.key, **params}, endpoint_label=path
        )
        return self._check(path, response.json())

    def _post(self, path: str, **data):
        response = self.transport.request(
            "POST", self.base_url + path, data={"key": self.key, **data}, endpoint_label=path
        )
        return self._check(path, response.json())

    @staticmethod
    def _check(path, payload):
        if isinstance(payload, dict) and payload.get("error"):
            raise ChannelError(f"BrickOwl {path}: {payload['error']}")
        return payload

    # -- id mapping ------------------------------------------------------------------------

    def _load_maps(self):
        if self._items is None:
            self._items = {
                e.external_id: (e.item.item_type, e.item.number, e.color_id)
                for e in CatalogExternalId.objects.filter(marketplace="brickowl").select_related("item")
            }
            self._colors = {
                e.external_id: e.color_id for e in ColorExternalId.objects.filter(marketplace="brickowl")
            }

    def _map(self, boid: str, bo_color) -> tuple[str | None, str | None, int | None]:
        self._load_maps()
        found = self._items.get(str(boid))
        if not found:
            return None, None, None
        item_type, number, color_id = found
        if color_id is None:
            color_id = self._colors.get(str(bo_color)) if bo_color not in (None, "") else 0
        return item_type, number, color_id

    def boid_for(self, lot) -> str | None:
        e = (CatalogExternalId.objects.filter(item=lot.item, marketplace="brickowl", color_id=lot.color_id).first()
             or CatalogExternalId.objects.filter(item=lot.item, marketplace="brickowl", color=None).first())
        return e.external_id if e else None

    # -- inventory -------------------------------------------------------------------------

    def fetch_inventory(self) -> list[RemoteLot]:
        rows = self._get("/inventory/list") or []
        lots = []
        for r in rows:
            item_type, number, color_id = self._map(r.get("boid"), r.get("color_id"))
            condition, completeness = CONDITION_MAP.get(r.get("con", ""), ("U", ""))
            lots.append(RemoteLot(
                external_id=str(r["lot_id"]), item_type=item_type, number=number, color_id=color_id,
                condition=condition, completeness=completeness if item_type == "S" else "",
                quantity=int(r.get("qty", r.get("quantity", 0)) or 0), price=dec(r.get("price")),
                remote_item_id=str(r.get("boid", "")), raw=r,
            ))
        return lots

    # -- orders ----------------------------------------------------------------------------

    def fetch_orders(self, since: datetime | None) -> list[RemoteOrder]:
        # order/list returns 500 orders unless told otherwise (maximum 5,000); update_time
        # makes BrickOwl itself return only orders changed since the last run.
        params = {"list_type": "store", "limit": ORDER_LIST_LIMIT, "sort_by": "updated"}
        if since:
            params["update_time"] = int(since.timestamp())
        summaries = self._get("/order/list", **params) or []
        if len(summaries) >= ORDER_LIST_LIMIT:
            raise ChannelError(f"BrickOwl returned {len(summaries)} orders, the maximum; older ones may be missing")
        orders = []
        for s in summaries:
            order_id = s["order_id"]
            detail = self._get("/order/view", order_id=order_id)
            items = self._get("/order/items", order_id=order_id) or []
            orders.append(self._order(detail, items))
        return orders

    def _order(self, d: dict, items: list[dict]) -> RemoteOrder:
        address = None
        if d.get("ship_country_code") or d.get("ship_country"):
            address = RemoteAddress(
                name=" ".join(filter(None, [d.get("ship_first_name"), d.get("ship_last_name")])),
                company=d.get("ship_company", "") or "",
                line1=d.get("ship_street_1", "") or "", line2=d.get("ship_street_2", "") or "",
                postal_code=d.get("ship_post_code", "") or "", city=d.get("ship_city", "") or "",
                region=d.get("ship_region", "") or "",
                country_code=d.get("ship_country_code") or d.get("ship_country", ""),
                phone=d.get("ship_phone", "") or "",
            )
        lines = []
        for i in items:
            item_type, number, color_id = self._map(i.get("boid"), i.get("color_id"))
            condition, completeness = CONDITION_MAP.get(i.get("condition", ""), ("U", ""))
            lines.append(RemoteOrderLine(
                external_lot_id=str(i.get("lot_id", "")), item_type=item_type, number=number,
                color_id=color_id, condition=condition, completeness=completeness if item_type == "S" else "",
                quantity=int(i.get("ordered_quantity", i.get("quantity", 0)) or 0),
                unit_price=dec(i.get("base_price", i.get("price"))), description=(i.get("name") or "")[:300],
            ))
        return RemoteOrder(
            ref=str(d["order_id"]),
            ordered_at=_when(d.get("iso_order_time") or d.get("order_time")),
            paid_at=_when(d.get("iso_payment_time") or d.get("payment_time")),
            status=STATUS_MAP.get(str(d.get("status", "")).lower(), SalesOrder.Status.AWAITING_PAYMENT),
            currency=d.get("base_currency") or d.get("currency") or "EUR",
            subtotal=dec(d.get("sub_total")),
            shipping=dec(d.get("ship_total")),
            discount=dec(d.get("coupon_discount")),
            vat_amount=dec(d.get("tax_amount")),
            grand_total=dec(d.get("total") or d.get("base_order_total")),
            buyer_name=address.name if address else d.get("buyer_name", ""),
            buyer_username=d.get("buyer_name", "") or "",
            buyer_email=d.get("customer_email", "") or "",
            shipping_method=d.get("shipping_method", "") or "",
            payment_method=d.get("payment_method_type", "") or "",
            shipping_address=address,
            lines=lines,
            raw=d,
        )

    # -- push ------------------------------------------------------------------------------

    def push(self, lot, external_id: str, quantity: int, price: Decimal) -> str:
        price_str = f"{Decimal(price):.3f}"
        if not external_id:
            if quantity <= 0:
                return ""
            boid = self.boid_for(lot)
            if not boid:
                raise ChannelError(f"No BrickOwl id known for {lot.item} colour {lot.color_id}")
            fields = {"boid": boid, "quantity": quantity, "price": price_str,
                      "condition": bo_condition(lot.condition, lot.completeness), "external_id": str(lot.pk)}
            if lot.item.item_type == "P":  # BrickOwl requires its own colour id for parts
                self._load_maps()
                bo_color = next((k for k, v in self._colors.items() if v == lot.color_id), None)
                if bo_color is None:
                    raise ChannelError(f"No BrickOwl colour known for BrickLink colour {lot.color_id}")
                fields["color_id"] = bo_color
            created = self._post("/inventory/create", **fields)
            return str(created["lot_id"])
        if quantity <= 0:
            self._post("/inventory/delete", lot_id=external_id)
            return ""
        self._post("/inventory/update", lot_id=external_id, absolute_quantity=quantity, price=price_str)
        return external_id
