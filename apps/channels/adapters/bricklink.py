"""BrickLink Store API v1 (OAuth 1.0a, 5,000 calls a day).

Docs: https://www.bricklink.com/v3/api.page
Order amounts are taken from `cost` (the seller's currency), not `disp_cost` (the buyer's).
BrickLink only accepts quantity changes as +/- deltas, so a push first reads the lot's
current quantity, then sends the difference to reach our absolute target.
"""

import base64
import hashlib
import hmac
import html
import secrets
import time
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote, urlencode

from apps.catalog.models import ItemType
from apps.channels.credentials import channel_secrets
from apps.sales.models import SalesOrder

from .base import ChannelAdapter, RemoteAddress, RemoteLot, RemoteOrder, RemoteOrderLine, dec

BASE_URL = "https://api.bricklink.com/api/store/v1"

TYPE_TO_BL = {
    ItemType.SET: "SET", ItemType.PART: "PART", ItemType.MINIFIG: "MINIFIG", ItemType.BOOK: "BOOK",
    ItemType.GEAR: "GEAR", ItemType.CATALOG: "CATALOG", ItemType.INSTRUCTION: "INSTRUCTION",
    ItemType.ORIGINAL_BOX: "ORIGINAL_BOX",
}
BL_TO_TYPE = {v: k.value for k, v in TYPE_TO_BL.items()}

STATUS_MAP = {
    "PENDING": SalesOrder.Status.AWAITING_PAYMENT,
    "UPDATED": SalesOrder.Status.AWAITING_PAYMENT,
    "PROCESSING": SalesOrder.Status.AWAITING_PAYMENT,
    "READY": SalesOrder.Status.AWAITING_PAYMENT,
    "NPB": SalesOrder.Status.AWAITING_PAYMENT,
    "PAID": SalesOrder.Status.TO_PICK,
    "PACKED": SalesOrder.Status.PACKED,
    "SHIPPED": SalesOrder.Status.SHIPPED,
    "RECEIVED": SalesOrder.Status.COMPLETED,
    "COMPLETED": SalesOrder.Status.COMPLETED,
    "OCBR": SalesOrder.Status.CANCELLED,
    "NPX": SalesOrder.Status.CANCELLED,
    "NRS": SalesOrder.Status.CANCELLED,
    "NSS": SalesOrder.Status.CANCELLED,
    "CANCELLED": SalesOrder.Status.CANCELLED,
    "PURGED": SalesOrder.Status.PURGED,
}

CREDENTIAL_FIELDS = ["consumer_key", "consumer_secret", "token_value", "token_secret"]


def _enc(value: str) -> str:
    return quote(str(value), safe="~-._")


def oauth_header(method: str, url: str, params: dict, creds: dict, *, nonce: str | None = None,
                 timestamp: str | None = None) -> str:
    """OAuth 1.0a HMAC-SHA1 Authorization header, as BrickLink expects."""
    oauth = {
        "oauth_consumer_key": creds["consumer_key"],
        "oauth_token": creds["token_value"],
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_version": "1.0",
    }
    all_params = {**{k: str(v) for k, v in (params or {}).items()}, **oauth}
    param_string = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(all_params.items()))
    base_string = "&".join([method.upper(), _enc(url), _enc(param_string)])
    key = f"{_enc(creds['consumer_secret'])}&{_enc(creds['token_secret'])}"
    signature = base64.b64encode(hmac.new(key.encode(), base_string.encode(), hashlib.sha1).digest()).decode()
    oauth["oauth_signature"] = signature
    return "OAuth " + ", ".join(f'{k}="{_enc(v)}"' for k, v in sorted(oauth.items()))


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _numbered(batches) -> list[dict]:
    """BrickLink returns order items as a list of batches; keep which batch each item came in."""
    return [{**i, "_batch": n} for n, batch in enumerate(batches, start=1) for i in batch]


class BrickLinkAdapter(ChannelAdapter):
    service = "bricklink"

    def __init__(self, channel, session=None):
        super().__init__(channel, session=session)
        self.base_url = (channel.base_url or BASE_URL).rstrip("/")
        self._creds = None

    @property
    def creds(self) -> dict:
        if self._creds is None:
            self._creds = channel_secrets(self.channel.credentials_ref or "BRICKLINK", CREDENTIAL_FIELDS)
        return self._creds

    def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None,
              label: str | None = None):
        url = self.base_url + path
        headers = {"Authorization": oauth_header(method, url, params or {}, self.creds)}
        response = self.transport.request(
            method, url + (("?" + urlencode(params)) if params else ""), json=body, headers=headers,
            endpoint_label=label or path,
        )
        payload = response.json()
        meta = payload.get("meta", {})
        if meta.get("code", 200) >= 400:
            from apps.channels.http import ChannelError

            raise ChannelError(f"BrickLink {path}: {meta.get('code')} {meta.get('message')} {meta.get('description')}")
        return payload.get("data")

    def _call_many(self, calls: list[tuple], *, workers: int = 6) -> list:
        """Several GET calls at once, each (path, params, label): the HTTP runs in parallel threads, answers come
        back in order. Raises like _call at the first failed answer."""
        from apps.channels.http import ChannelError

        requests_ = []
        for path, params, label in calls:
            url = self.base_url + path
            requests_.append({"method": "GET", "url": url + (("?" + urlencode(params)) if params else ""),
                              "headers": {"Authorization": oauth_header("GET", url, params or {}, self.creds)},
                              "endpoint_label": label or path})
        out = []
        for (path, _p, _l), response in zip(calls, self.transport.request_many(requests_, workers=workers)):
            payload = response.json()
            meta = payload.get("meta", {})
            if meta.get("code", 200) >= 400:
                raise ChannelError(f"BrickLink {path}: {meta.get('code')} {meta.get('message')} "
                                   f"{meta.get('description')}")
            out.append(payload.get("data"))
        return out

    # -- inventory -------------------------------------------------------------------------

    def fetch_inventory(self) -> list[RemoteLot]:
        rows = self._call("GET", "/inventories") or []
        return [self._lot(r) for r in rows]

    @staticmethod
    def _lot(r: dict) -> RemoteLot:
        item = r.get("item", {})
        return RemoteLot(
            external_id=str(r["inventory_id"]),
            item_type=BL_TO_TYPE.get(item.get("type")),
            number=item.get("no"),
            color_id=int(r.get("color_id") or 0),
            condition=r.get("new_or_used", "N"),
            completeness=r.get("completeness", "") if item.get("type") == "SET" else "",
            quantity=int(r.get("quantity", 0)),
            price=dec(r.get("unit_price")),
            raw=r,
        )

    # -- orders ----------------------------------------------------------------------------

    def fetch_orders(self, since: datetime | None) -> list[RemoteOrder]:
        summaries = self._call("GET", "/orders", {"direction": "in"}) or []
        orders = []
        for s in summaries:
            changed = _when(s.get("date_status_changed")) or _when(s.get("date_ordered"))
            if since and changed and changed <= since:
                continue
            if STATUS_MAP.get(s.get("status", "")) == SalesOrder.Status.PURGED:
                orders.append(self._order(s, []))  # details are gone on BrickLink: the status is all there is
                continue
            order_id = s["order_id"]
            detail = self._call("GET", f"/orders/{order_id}", label="/orders/{id}")
            batches = self._call("GET", f"/orders/{order_id}/items", label="/orders/{id}/items") or []
            order = self._order(detail, _numbered(batches))
            order.messages = self._messages(order_id)
            orders.append(order)
        return orders

    def order_refs(self) -> list[str]:
        """Open and filed orders received (2 calls)."""
        rows = []
        for filed in ("false", "true"):
            rows += self._call("GET", "/orders", {"direction": "in", "filed": filed}) or []
        rows.sort(key=lambda s: _when(s.get("date_ordered")) or datetime.min.replace(tzinfo=UTC))
        self.list_statuses = {str(s["order_id"]): STATUS_MAP.get(s.get("status", "")) for s in rows}
        self.list_rows = {str(s["order_id"]): s for s in rows}
        return list(dict.fromkeys(str(s["order_id"]) for s in rows))

    def fetch_history_order(self, ref: str) -> RemoteOrder:
        """Order + items only (2 calls; no messages or feedback for old orders).

        A purged order has lost its details on BrickLink: it is then kept with what the order list still
        gives (date, buyer, totals, status), without lines."""
        from apps.channels.http import ChannelError, ChannelUnavailable

        row = getattr(self, "list_rows", {}).get(ref)
        try:
            detail = self._call("GET", f"/orders/{ref}", label="/orders/{id}")
        except ChannelUnavailable:
            raise
        except ChannelError:
            if row and STATUS_MAP.get(row.get("status", "")) == SalesOrder.Status.PURGED:
                return self._order(row, [])
            raise
        if row and STATUS_MAP.get(row.get("status", "")) == SalesOrder.Status.PURGED:
            try:
                batches = self._call("GET", f"/orders/{ref}/items", label="/orders/{id}/items") or []
            except ChannelUnavailable:
                raise
            except ChannelError:
                batches = []
            return self._order(detail, _numbered(batches))
        batches = self._call("GET", f"/orders/{ref}/items", label="/orders/{id}/items") or []
        return self._order(detail, _numbered(batches))

    def fetch_order(self, ref: str) -> RemoteOrder:
        detail = self._call("GET", f"/orders/{ref}", label="/orders/{id}")
        batches = self._call("GET", f"/orders/{ref}/items", label="/orders/{id}/items") or []
        order = self._order(detail, _numbered(batches))
        order.messages = self._messages(ref)
        return order

    def member_feedback(self, username: str) -> dict:
        """A member's feedback totals on BrickLink: {"praise", "neutral", "complaint"} (1 API call)."""
        from urllib.parse import quote

        data = self._call("GET", f"/members/{quote(username, safe='')}/ratings", label="/members/{name}/ratings") or {}
        rating = data.get("rating") or {}
        return {k: int(rating.get(k.upper()) or 0) for k in ("praise", "neutral", "complaint")}

    def _messages(self, order_id) -> list[dict] | None:
        """The messages buyer and seller sent about the order (None when BrickLink refuses)."""
        from apps.channels.http import ChannelError

        try:
            rows = self._call("GET", f"/orders/{order_id}/messages", label="/orders/{id}/messages") or []
        except ChannelError:
            return None
        out = [{"from": m.get("from", ""), "subject": html.unescape(m.get("subject", "") or ""),
                "body": html.unescape(m.get("body", "") or ""), "sent_at": m.get("dateSent", "")} for m in rows]
        try:
            feedback = self._call("GET", f"/orders/{order_id}/feedback", label="/orders/{id}/feedback") or []
        except ChannelError:
            feedback = []
        ratings = {0: "Praise", 1: "Neutral", 2: "Complaint"}
        out += [{"from": f.get("from", ""), "subject": f"Feedback: {ratings.get(f.get('rating'), '')}".strip(": "),
                 "body": html.unescape(f.get("comment", "") or ""), "sent_at": f.get("date_rated", ""),
                 "feedback": True} for f in feedback]
        return out

    @staticmethod
    def _order(d: dict, items: list[dict]) -> RemoteOrder:
        cost = d.get("cost", {})
        payment = d.get("payment", {})
        shipping = d.get("shipping", {})
        addr = shipping.get("address") or {}
        name = addr.get("name") or {}
        address = None
        if addr:
            address = RemoteAddress(
                name=name.get("full") or " ".join(filter(None, [name.get("first"), name.get("last")])),
                line1=addr.get("address1", ""), line2=addr.get("address2", ""),
                postal_code=addr.get("postal_code", ""), city=addr.get("city", ""),
                region=addr.get("state", ""), country_code=addr.get("country_code", ""),
                phone=addr.get("phone_number", ""),
            )
        subtotal = dec(cost.get("subtotal"))
        grand_total = dec(cost.get("grand_total"))
        return RemoteOrder(
            ref=str(d["order_id"]),
            ordered_at=_when(d.get("date_ordered")),
            paid_at=_when(payment.get("date_paid")),
            status=STATUS_MAP.get(d.get("status", ""), SalesOrder.Status.AWAITING_PAYMENT),
            currency=cost.get("currency_code", "EUR"),
            subtotal=subtotal,
            shipping=dec(cost.get("shipping")),
            insurance=dec(cost.get("insurance")),
            surcharge=dec(cost.get("etc1")) + dec(cost.get("etc2")),
            discount=dec(cost.get("coupon")),
            vat_amount=dec(cost.get("vat_amount")),
            grand_total=grand_total,
            buyer_name=address.name if address else d.get("buyer_name", ""),
            buyer_username=d.get("buyer_name", ""),
            buyer_email=d.get("buyer_email", ""),
            shipping_method=shipping.get("method", ""),
            payment_method=payment.get("method", ""),
            seller_remarks=html.unescape(d.get("remarks") or ""),
            shipping_address=address,
            lines=[
                RemoteOrderLine(
                    external_lot_id=str(i.get("inventory_id", "")),
                    item_type=BL_TO_TYPE.get(i.get("item", {}).get("type")),
                    number=i.get("item", {}).get("no"),
                    color_id=int(i.get("color_id") or 0),
                    condition=i.get("new_or_used", "N"),
                    completeness=i.get("completeness", "") if i.get("item", {}).get("type") == "SET" else "",
                    quantity=int(i.get("quantity", 0)),
                    unit_price=dec(i.get("unit_price_final", i.get("unit_price"))),
                    description=i.get("item", {}).get("name", "")[:300],
                    batch=i.get("_batch", 1),
                )
                for i in items
            ],
            raw=d,
        )

    # -- push ------------------------------------------------------------------------------

    def push(self, lot, external_id: str, quantity: int, price: Decimal) -> str:
        price_str = f"{Decimal(price):.4f}"
        if not external_id:
            if quantity <= 0:
                return ""
            created = self._call("POST", "/inventories", body={
                "item": {"no": lot.item.number, "type": TYPE_TO_BL[ItemType(lot.item.item_type)]},
                "color_id": lot.color_id,
                "quantity": quantity,
                "unit_price": price_str,
                "new_or_used": lot.condition,
                "completeness": lot.completeness or ("C" if lot.item.item_type == ItemType.SET else ""),
                "description": lot.comments,
                "bulk": lot.bulk,
                "is_retain": False,
                "is_stock_room": False,
            })
            return str(created["inventory_id"])
        if quantity <= 0:
            self._call("DELETE", f"/inventories/{external_id}", label="/inventories/{id}")
            return ""
        current = self._call("GET", f"/inventories/{external_id}", label="/inventories/{id}")
        delta = quantity - int(current.get("quantity", 0))
        body = {"unit_price": price_str}
        if delta:
            body["quantity"] = f"{delta:+d}"
        self._call("PUT", f"/inventories/{external_id}", body=body, label="/inventories/{id}")
        return external_id
