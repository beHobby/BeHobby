"""BrickOwl API v1 (key in every request).

Docs: https://www.brickowl.com/api_docs (requests only; the answers' field names below
were confirmed with `manage.py probe_channel BrickOwl` on 29 November 2026).

BrickOwl has its own item ids (BOIDs; a part's lot carries the design BOID plus a colour
suffix, 771344-38) and colour ids. We map them to
BrickLink numbers:
* colours: catalog/color_list gives each BrickOwl colour its BrickLink ids (bl_ids);
* items: the "ids" list BrickOwl sends with items (when it holds a BrickLink number), or
  catalog/id_lookup with id_type=bl_item_no for each of our items (map_brickowl_ids).
Both are stored in CatalogExternalId / ColorExternalId. A lot that does not map yet is
still returned, with item_type None, so the comparison report can list it.
Rate limit: 600 requests a minute.
"""

from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

from apps.catalog.models import CatalogExternalId, CatalogItem, ColorExternalId, ItemType
from apps.channels.credentials import channel_secret
from apps.channels.http import ChannelError
from apps.sales.models import SalesOrder

from .base import ChannelAdapter, RemoteAddress, RemoteLot, RemoteOrder, RemoteOrderLine, dec

BASE_URL = "https://api.brickowl.com/v1"
ORDER_LIST_LIMIT = 5000

# BrickOwl item types <-> ours
BO_TYPES = {
    ItemType.PART: "Part", ItemType.SET: "Set", ItemType.MINIFIG: "Minifigure", ItemType.GEAR: "Gear",
    ItemType.INSTRUCTION: "Instructions", ItemType.ORIGINAL_BOX: "Packaging",
}
FROM_BO_TYPE = {v.lower(): k.value for k, v in BO_TYPES.items()}
# Names BrickOwl may use for a BrickLink number in an item's "ids" list.
BL_ID_TYPES = {"bl_item_no", "bricklink", "bl", "bl_id"}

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


# 2 Payment Received, 3 Processing, 4 Processed, 5 Shipped, 6 Received
PAID_STATUS_IDS = {"2", "3", "4", "5", "6"}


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

    def _learn(self, boid: str, row: dict):
        """Map a BOID from the BrickLink number BrickOwl itself sends in the row's "ids" list."""
        item_type = FROM_BO_TYPE.get(str(row.get("type", "")).lower())
        bl_no = next((i.get("id") for i in row.get("ids") or []
                      if str(i.get("type", "")).lower() in BL_ID_TYPES and i.get("id")), None)
        if not (item_type and bl_no):
            return None
        item = CatalogItem.objects.filter(item_type=item_type, number=bl_no).first()
        if item is None:
            return None
        CatalogExternalId.objects.get_or_create(
            item=item, color=None, marketplace="brickowl", external_id=boid, defaults={"source": "brickowl_ids"}
        )
        self._items[boid] = (item.item_type, item.number, None)
        return self._items[boid]

    def _map(self, boid, bo_color, row: dict | None = None) -> tuple[str | None, str | None, int | None]:
        self._load_maps()
        boid = str(boid or "")
        found = self._items.get(boid) or (self._learn(boid, row) if row and boid else None)
        if not found and "-" in boid:
            # Lots of parts carry a coloured BOID ("771344-38"): the design BOID plus BrickOwl's colour id.
            base, _, suffix = boid.rpartition("-")
            found = self._items.get(base)
            if found and bo_color in (None, "", "0", 0) and suffix.isdigit():
                bo_color = suffix
        if not found:
            return None, None, None
        item_type, number, color_id = found
        if color_id is None:
            color_id = self._colors.get(str(bo_color)) if bo_color not in (None, "", "0", 0) else 0
        return item_type, number, color_id

    def sync_colors(self) -> int:
        """Store each BrickOwl colour's BrickLink id. Returns how many colours were mapped."""
        from apps.catalog.models import Color

        known = set(Color.objects.values_list("id", flat=True))
        rows = self._get("/catalog/color_list") or {}
        rows = rows.values() if isinstance(rows, dict) else rows
        mapped = 0
        for c in rows:
            bl_ids = [int(b) for b in c.get("bl_ids") or [] if str(b).isdigit()]
            if not bl_ids or bl_ids[0] not in known:
                continue
            ColorExternalId.objects.update_or_create(
                color_id=bl_ids[0], marketplace="brickowl", defaults={"external_id": str(c["id"])}
            )
            mapped += 1
        self._items = None  # reload maps on next use
        return mapped

    def lookup_boid(self, item) -> str | None:
        """Ask BrickOwl for the BOID of one of our catalogue items (one API call)."""
        bo_type = BO_TYPES.get(ItemType(item.item_type))
        if not bo_type:
            return None
        found = self._get("/catalog/id_lookup", id=item.number, type=bo_type, id_type="bl_item_no") or {}
        boids = found.get("boids") if isinstance(found, dict) else None
        if not boids:
            return None
        # Several BOIDs for one BrickLink number happen (variants): all of them are kept, so a
        # BrickOwl lot on any of them is recognised.
        for boid in boids:
            CatalogExternalId.objects.get_or_create(
                item=item, color=None, marketplace="brickowl", external_id=str(boid),
                defaults={"source": "brickowl_lookup"},
            )
        return str(boids[0])

    def pair_unknown(self, remote_lots) -> tuple[int, list]:
        """Place BrickOwl lots whose BOID we don't know by pairing them with our unlinked lots.

        BrickOwl's catalogue lookup (BOID -> BrickLink number) is closed to normal API keys
        (403 Access Denied). Bricqer listed these lots from our stock, so the BrickOwl lot has
        our lot's condition, colour, quantity and channel price. When exactly one unlinked lot
        of ours fits all four, its item gets that BOID. Returns (paired, [unpaired remote lots]).
        """
        from django.db.models import Sum
        from django.db.models.functions import Coalesce

        from apps.channels.models import Listing
        from apps.channels.pricing import channel_price, channel_rule
        from apps.inventory.models import Lot

        self._load_maps()
        rule = channel_rule(self.channel)
        linked = set(Listing.objects.filter(channel=self.channel).exclude(external_id="")
                     .values_list("lot_id", flat=True))
        ours = [
            lot for lot in Lot.objects.filter(status=Lot.Status.ACTIVE, is_listed=True).exclude(pk__in=linked)
            .select_related("item").annotate(qty=Coalesce(Sum("batches__quantity_remaining"), 0))
            if lot.qty > 0
        ]
        expected = {lot.pk: (self.channel.shown_quantity(lot.qty), channel_price(lot.price, self.channel, rule))
                    for lot in ours}
        used, paired, unpaired = set(), 0, []
        for r in remote_lots:
            boid = str(r.remote_item_id or "")
            base, _, suffix = boid.rpartition("-")
            if not (base and suffix.isdigit()):
                base, suffix = boid, str((r.raw or {}).get("color_id") or "")
            color = self._colors.get(suffix) if suffix not in ("", "0") else 0
            fits = [
                lot for lot in ours
                if lot.pk not in used and color is not None and lot.color_id == color
                and lot.condition == r.condition and expected[lot.pk][0] == r.quantity
                and abs(expected[lot.pk][1] - r.price) <= Decimal("0.01")
                and not (r.completeness and lot.completeness and r.completeness != lot.completeness)
            ]
            if len(fits) != 1:
                unpaired.append(r)
                continue
            lot = fits[0]
            used.add(lot.pk)
            CatalogExternalId.objects.get_or_create(
                item=lot.item, color=None, marketplace="brickowl", external_id=base,
                defaults={"source": "brickowl_pairing"},
            )
            paired += 1
        self._items = None  # reload the map on next use
        return paired, unpaired

    def boid_for(self, lot) -> str | None:
        e = (CatalogExternalId.objects.filter(item=lot.item, marketplace="brickowl", color_id=lot.color_id).first()
             or CatalogExternalId.objects.filter(item=lot.item, marketplace="brickowl", color=None).first())
        return e.external_id if e else None

    # -- inventory -------------------------------------------------------------------------

    def fetch_inventory(self) -> list[RemoteLot]:
        rows = self._get("/inventory/list") or []
        lots = []
        for r in rows:
            item_type, number, color_id = self._map(r.get("boid"), r.get("color_id"), r)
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

    def order_refs(self) -> list[str]:
        """All store orders in one call (BrickOwl lists up to 5,000), oldest first."""
        rows = self._get("/order/list", list_type="store", limit=ORDER_LIST_LIMIT, sort_by="created") or []
        return sorted((str(s["order_id"]) for s in rows), key=lambda r: int(r) if r.isdigit() else 0)

    def fetch_order(self, ref: str) -> RemoteOrder:
        return self._order(self._get("/order/view", order_id=ref), self._get("/order/items", order_id=ref) or [])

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
            item_type, number, color_id = self._map(i.get("boid"), i.get("color_id"), i)
            condition, completeness = CONDITION_MAP.get(i.get("condition", ""), ("U", ""))
            lines.append(RemoteOrderLine(
                external_lot_id=str(i.get("lot_id", "")), item_type=item_type, number=number,
                color_id=color_id, condition=condition, completeness=completeness if item_type == "S" else "",
                quantity=int(i.get("ordered_quantity", i.get("quantity", 0)) or 0),
                unit_price=dec(i.get("base_price", i.get("price"))), description=(i.get("name") or "")[:300],
            ))
        paid = str(d.get("status_id", "")) in PAID_STATUS_IDS
        return RemoteOrder(
            buyer_note=next((str(d[k]) for k in ("buyer_note", "customer_note", "note", "order_note", "comments")
                             if d.get(k)), ""),
            ref=str(d["order_id"]),
            ordered_at=_when(d.get("iso_order_time") or d.get("order_time")),
            # BrickOwl gives no payment time; buyers pay at checkout, so a paid order counts as paid when placed.
            paid_at=_when(d.get("iso_order_time") or d.get("order_time")) if paid else None,
            status=STATUS_MAP.get(str(d.get("status", "")).lower(), SalesOrder.Status.AWAITING_PAYMENT),
            currency=d.get("base_currency") or d.get("currency") or "EUR",
            subtotal=dec(d.get("sub_total")),
            shipping=dec(d.get("ship_total")),
            discount=dec(d.get("coupon_discount")),
            vat_amount=dec(d.get("tax_amount")),
            channel_fee=dec(d.get("brickowl_fee")),
            grand_total=dec(d.get("base_order_total") or d.get("total")),
            buyer_name=address.name if address else d.get("buyer_name", ""),
            buyer_username=d.get("customer_username", "") or "",
            buyer_email=d.get("customer_email", "") or "",
            shipping_method=d.get("ship_method_name", "") or "",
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
