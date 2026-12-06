"""WooCommerce REST API v3 on behobby.com (consumer key + secret over HTTPS).

Products are variable: product SKU = type letter + BrickLink number (S75367-1), and each
variation SKU adds condition + a colour number (S75367-1N0, P2821N51). That colour number is
the shop's own (Bricqer's), not BrickLink's: P2821N51 is Medium Nougat, BrickLink colour 150.
So the colour comes from the variation's colour attribute (pa_color), matched by name to our
BrickLink colours; the number is only used when a variation has no colour name (sets: 0).
A lot's external id here is "<product id>:<variation id>".

Creating new products with full content (titles, descriptions, images, categories) is a
later step; until then a push only updates existing variations.
"""

import re
from datetime import date, datetime
from decimal import Decimal

from apps.catalog.models import Color, ItemType
from apps.channels.credentials import channel_secrets
from apps.channels.http import ChannelError
from apps.sales.models import SalesOrder

from .base import ChannelAdapter, RemoteAddress, RemoteLot, RemoteOrder, RemoteOrderLine, dec

PER_PAGE = 100
# Ask WordPress only for the fields we read: full products carry images, translations and
# meta data and are many times larger and slower to build.
PRODUCT_FIELDS = "id,sku"
VARIATION_FIELDS = "id,sku,stock_quantity,regular_price,price,attributes"
BATCH = 100  # products per round of parallel variation requests
WORKERS = 8  # parallel requests to the shop; kept low so the site stays fast for buyers
TYPE_LETTERS = {t.value for t in ItemType}
VARIATION_SUFFIX = re.compile(r"^(?P<condition>[NU])(?P<color>\d+)$")

STATUS_MAP = {
    "pending": SalesOrder.Status.AWAITING_PAYMENT,
    "on-hold": SalesOrder.Status.AWAITING_PAYMENT,
    "checkout-draft": SalesOrder.Status.AWAITING_PAYMENT,
    "processing": SalesOrder.Status.TO_PICK,
    "completed": SalesOrder.Status.COMPLETED,
    "cancelled": SalesOrder.Status.CANCELLED,
    "refunded": SalesOrder.Status.CANCELLED,
    "failed": SalesOrder.Status.CANCELLED,
}
# Statuses added by pre-order plugins (the order is paid, the item comes in later).
PRE_ORDER_STATUSES = {"pre-ordered", "pre-order", "preorder", "preordered"}

# behobby.com pre-orders: order meta _bh_preorder=yes until _bh_po_released is set (then "processing");
# pre-ordered lines carry _bh_preorder_line=yes and a visible "Expected in stock: 3 December 2026" field.
MONTHS = {name: i for i, names in enumerate([
    ("january", "janvier", "januar", "januari"), ("february", "février", "fevrier", "februar", "februari"),
    ("march", "mars", "märz", "maerz", "maart"), ("april", "avril", "april"), ("may", "mai", "mei"),
    ("june", "juin", "juni"), ("july", "juillet", "juli"), ("august", "août", "aout", "augustus"),
    ("september", "septembre"), ("october", "octobre", "oktober"), ("november", "novembre"),
    ("december", "décembre", "decembre", "dezember")], start=1) for name in names}


def _meta(items, key):
    for m in items or []:
        if m.get("key") == key:
            return m.get("value")
    return None


def expected_date(text) -> date | None:
    """'Expected in stock: 3 December 2026' (also French/German/Dutch month names, or 2026-12-03)."""
    text = str(text or "").lower()
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"(\d{1,2})\.?\s+([a-zéûä]+)\s+(\d{4})", text)
    if m and m[2] in MONTHS:
        try:
            return date(int(m[3]), MONTHS[m[2]], int(m[1]))
        except ValueError:
            return None
    return None


def pre_order(o) -> tuple[str, date | None, bool]:
    """(hold reason, expected date, released) for a WooCommerce order."""
    meta = o.get("meta_data")
    flagged = str(_meta(meta, "_bh_preorder") or "").lower() == "yes"
    released = bool(_meta(meta, "_bh_po_released"))
    waiting = o.get("status", "") in PRE_ORDER_STATUSES or (flagged and not released)
    expected = None
    for li in o.get("line_items") or []:
        if str(_meta(li.get("meta_data"), "_bh_preorder_line") or "").lower() == "yes" or flagged:
            for m in li.get("meta_data") or []:
                found = expected_date(m.get("display_value") or m.get("value"))
                if found and (expected is None or found > expected):
                    expected = found
    return ("Pre-order" if waiting else ""), (expected if waiting else None), (flagged and released)


def parse_variation_sku(product_sku: str, variation_sku: str):
    """('S75367-1', 'S75367-1N0') -> ('S', '75367-1', 'N', 0); None when it does not follow the pattern."""
    product_sku = (product_sku or "").strip()
    variation_sku = (variation_sku or "").strip()
    if len(product_sku) < 2 or product_sku[0] not in TYPE_LETTERS or not variation_sku.startswith(product_sku):
        return None
    m = VARIATION_SUFFIX.match(variation_sku[len(product_sku):])
    if not m:
        return None
    return product_sku[0], product_sku[1:], m["condition"], int(m["color"])


def color_key(name: str) -> str:
    """'Light Bluish Gray', 'light-bluish-gray' and 'Light Bluish Grey' all give 'lightbluishgray'."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().replace("grey", "gray"))


def color_name(attributes) -> str:
    """The colour name from a variation's attributes or an order line's meta data, '' when none."""
    for a in attributes or []:
        key = (a.get("slug") or a.get("key") or a.get("name") or "").lower()
        if key in ("pa_color", "pa_colour", "color", "colour"):
            return str(a.get("option") or a.get("display_value") or a.get("value") or "")
    return ""


def _when(value) -> datetime | None:
    if not value:
        return None
    text = str(value)
    if not text.endswith("Z") and "+" not in text[10:]:
        text += "+00:00"  # *_gmt fields carry no offset
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _address(a: dict | None) -> RemoteAddress | None:
    if not a or not (a.get("country") or a.get("address_1")):
        return None
    return RemoteAddress(
        name=" ".join(filter(None, [a.get("first_name"), a.get("last_name")])),
        company=a.get("company", "") or "", line1=a.get("address_1", "") or "", line2=a.get("address_2", "") or "",
        postal_code=a.get("postcode", "") or "", city=a.get("city", "") or "", region=a.get("state", "") or "",
        country_code=a.get("country", "") or "", phone=a.get("phone", "") or "",
    )


class WooCommerceAdapter(ChannelAdapter):
    service = "woocommerce"

    def __init__(self, channel, session=None):
        super().__init__(channel, session=session)
        if not channel.base_url:
            raise ValueError(f"{channel}: base_url (e.g. https://behobby.com) is required")
        self.api = channel.base_url.rstrip("/") + "/wp-json/wc/v3"
        self._auth = None
        self.progress = None  # optional callable(done, total) for long reads
        self._colors = None

    @property
    def colors(self) -> dict[str, int]:
        """Our colours by name key -> BrickLink colour id (names used twice are left out)."""
        if self._colors is None:
            seen: dict[str, set] = {}
            for pk, name in Color.objects.values_list("id", "name"):
                seen.setdefault(color_key(name), set()).add(pk)
            self._colors = {k: next(iter(ids)) for k, ids in seen.items() if len(ids) == 1}
        return self._colors

    def _color(self, name: str, number: int | None):
        """(BrickLink colour id, ok). A colour name wins; a name we don't know means no match."""
        if name:
            pk = self.colors.get(color_key(name))
            return (pk, True) if pk is not None else (None, False)
        return number, True

    @property
    def auth(self):
        if self._auth is None:
            c = channel_secrets(self.channel.credentials_ref or "WOOCOMMERCE", ["consumer_key", "consumer_secret"])
            self._auth = (c["consumer_key"], c["consumer_secret"])
        return self._auth

    def _get_all(self, path: str, label: str, page_from: int = 1, **params) -> list[dict]:
        rows, page = [], page_from
        while True:
            response = self.transport.request(
                "GET", self.api + path, params={"per_page": PER_PAGE, "page": page, **params}, auth=self.auth,
                endpoint_label=label,
            )
            batch = response.json()
            rows.extend(batch)
            if len(batch) < PER_PAGE:
                return rows
            page += 1

    # -- inventory -------------------------------------------------------------------------

    def fetch_inventory(self) -> list[RemoteLot]:
        if self.progress:
            self.progress(0, None)
        products = self._get_all("/products", "/products", type="variable", status="any", _fields=PRODUCT_FIELDS)
        lots = []
        # Variations are asked for several products at a time: one request each is slow on WordPress.
        for start in range(0, len(products), BATCH):
            batch = products[start:start + BATCH]
            answers = self.transport.request_many([
                {"method": "GET", "url": f"{self.api}/products/{p['id']}/variations",
                 "params": {"per_page": PER_PAGE, "page": 1, "_fields": VARIATION_FIELDS}, "auth": self.auth,
                 "endpoint_label": "/products/{id}/variations"}
                for p in batch
            ], workers=WORKERS)
            for product, answer in zip(batch, answers):
                variations = answer.json()
                if len(variations) == PER_PAGE:  # rare: more than 100 variations, read the rest one by one
                    variations += self._get_all(f"/products/{product['id']}/variations", "/products/{id}/variations",
                                                page_from=2, _fields=VARIATION_FIELDS)
                lots.extend(self._lot(product, v) for v in variations)
            if self.progress:
                self.progress(min(start + BATCH, len(products)), len(products))
        return lots

    def _lot(self, product: dict, v: dict) -> RemoteLot:
        parsed = parse_variation_sku(product.get("sku", ""), v.get("sku", ""))
        item_type, number, condition, color_id = parsed or (None, None, "U", None)
        if parsed:
            color_id, ok = self._color(color_name(v.get("attributes")), color_id)
            if not ok:
                item_type = None  # reported as not mapped, with its SKU
        return RemoteLot(
            external_id=f"{product['id']}:{v['id']}", item_type=item_type, number=number,
            color_id=color_id, condition=condition, completeness="",
            quantity=int(v.get("stock_quantity") or 0),
            price=dec(v.get("regular_price") or v.get("price")),
            remote_item_id=str(product["id"]), sku=v.get("sku", ""), raw=v,
        )

    # -- orders ----------------------------------------------------------------------------

    def fetch_orders(self, since: datetime | None) -> list[RemoteOrder]:
        params = {"orderby": "modified", "order": "asc"}
        if since:
            params["modified_after"] = since.isoformat()
        return [self._order(o) for o in self._get_all("/orders", "/orders", **params)]

    def order_refs(self) -> list[str]:
        """Every shop order (paged, 100 per call), oldest first."""
        self._history = {str(o.get("id")): o for o in self._get_all("/orders", "/orders", orderby="date", order="asc")}
        return list(self._history)

    def fetch_history_order(self, ref: str) -> RemoteOrder:
        cached = getattr(self, "_history", {}).get(ref)
        return self._order(cached) if cached is not None else self.fetch_order(ref)

    def fetch_order(self, ref: str) -> RemoteOrder:
        response = self.transport.request("GET", f"{self.api}/orders/{ref}", auth=self.auth,
                                          endpoint_label="/orders/{id}")
        return self._order(response.json())

    def _order(self, o: dict) -> RemoteOrder:
        lines, subtotal = [], Decimal("0")
        for li in o.get("line_items", []):
            qty = int(li.get("quantity") or 0)
            line_total = dec(li.get("total")) + dec(li.get("total_tax"))
            subtotal += line_total
            parsed = None
            sku = li.get("sku", "") or ""
            # The line only carries the variation SKU; the product SKU is everything before condition + colour.
            m = re.match(r"^(?P<product>[A-Z].+?)(?P<suffix>[NU]\d+)$", sku)
            if m:
                parsed = parse_variation_sku(m["product"], sku)
            item_type, number, condition, color_id = parsed or (None, None, "U", None)
            if parsed:
                color_id, ok = self._color(color_name(li.get("meta_data")), color_id)
                if not ok:
                    item_type = None
            lines.append(RemoteOrderLine(
                external_lot_id=f"{li.get('product_id')}:{li.get('variation_id')}", item_type=item_type,
                number=number, color_id=color_id, condition=condition, quantity=qty,
                unit_price=(line_total / qty).quantize(Decimal("0.0001")) if qty else Decimal("0"),
                description=(li.get("name") or "")[:300], sku=sku,
            ))
        hold, until, released = pre_order(o)
        shipping_lines = o.get("shipping_lines") or [{}]
        billing = _address(o.get("billing"))
        shipping = _address(o.get("shipping")) or billing
        return RemoteOrder(
            buyer_note=o.get("customer_note") or "",
            ref=str(o.get("number") or o["id"]),
            ordered_at=_when(o.get("date_created_gmt")),
            paid_at=_when(o.get("date_paid_gmt")),
            status=STATUS_MAP.get(o.get("status", ""), SalesOrder.Status.AWAITING_PAYMENT),
            hold_reason=hold, hold_until=until, hold_released=released,
            currency=o.get("currency", "EUR"),
            subtotal=subtotal,
            shipping=dec(o.get("shipping_total")) + dec(o.get("shipping_tax")),
            discount=dec(o.get("discount_total")) + dec(o.get("discount_tax")),
            vat_amount=dec(o.get("total_tax")),
            grand_total=dec(o.get("total")),
            buyer_name=billing.name if billing else "",
            buyer_email=(o.get("billing") or {}).get("email", ""),
            shipping_method=shipping_lines[0].get("method_title", ""),
            payment_method=o.get("payment_method_title", ""),
            shipping_address=shipping,
            billing_address=billing,
            lines=lines,
            raw=o,
        )

    # -- push ------------------------------------------------------------------------------

    def set_picture(self, external_id: str, url: str, alt: str = "") -> None:
        """WooCommerce downloads the picture from BeSync into its media library and shows it on the variation
        (one picture per variation)."""
        product_id, variation_id = external_id.split(":")
        self.transport.request(
            "PUT", f"{self.api}/products/{product_id}/variations/{variation_id}", auth=self.auth,
            json={"image": {"src": url, "alt": alt[:200]}},
            endpoint_label="/products/{id}/variations/{id}",
        )

    def push(self, lot, external_id: str, quantity: int, price: Decimal) -> str:
        if not external_id:
            raise ChannelError(
                f"{lot.variation_sku} is not on behobby.com yet; creating products comes with the product content step"
            )
        product_id, variation_id = external_id.split(":")
        self.transport.request(
            "PUT", f"{self.api}/products/{product_id}/variations/{variation_id}", auth=self.auth,
            json={"manage_stock": True, "stock_quantity": max(quantity, 0), "regular_price": f"{Decimal(price):.2f}"},
            endpoint_label="/products/{id}/variations/{id}",
        )
        return external_id
