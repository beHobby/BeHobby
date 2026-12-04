"""A purchase from an order you bought on BrickLink or Brick Owl, fetched by its order number.

The order gives the seller, date, currency, items with the price paid, shipping and other charges. Its items go
through the same matching and check page as a sheet (table_import), so an item BeSync can't place is shown to fix,
never dropped. Shipping and charges become extra costs on the receipt the order brings in.

BrickLink: GET /orders/{id} and /orders/{id}/items (2 calls) work for orders you bought too; amounts are in the
order's currency (`cost`). Brick Owl: order/view and order/items; whether Brick Owl serves orders you bought as a
customer is not confirmed yet, so a refusal is shown as is.
"""

from decimal import Decimal

from django.db.models import Max

from apps.channels.models import Channel

from .models import Purchase, PurchaseCost
from .table_import import SheetRow

LABELS = {Channel.Kind.BRICKLINK: "BrickLink", Channel.Kind.BRICKOWL: "Brick Owl"}


class OrderImportError(ValueError):
    pass


def order_label(kind: str, ref: str) -> str:
    return f"{LABELS.get(kind, kind)} {ref}"


def fetch(kind: str, ref: str, session=None):
    """(RemoteOrder, seller name) of an order you bought."""
    from apps.channels.adapters import adapter_for
    from apps.channels.http import ChannelError
    from apps.sales.models import SalesOrder

    ref = "".join(ch for ch in str(ref) if ch.isdigit())
    if not ref:
        raise OrderImportError("Type the order number")
    if kind not in LABELS:
        raise OrderImportError("Choose BrickLink or Brick Owl")
    channel = Channel.objects.filter(kind=kind).order_by("id").first()
    if channel is None:
        raise OrderImportError(f"No {LABELS[kind]} connection in BeSync yet")
    if SalesOrder.objects.filter(channel__kind=kind, channel_order_ref=ref).exists():
        raise OrderImportError(f"{order_label(kind, ref)} is an order your store sold, not one you bought")
    from django.db.models import Q

    label = order_label(kind, ref)
    existing = Purchase.objects.filter(Q(supplier_order_no=label) | Q(notes__contains=f": {label}")).first()
    if existing is not None:
        raise OrderImportError(f"{order_label(kind, ref)} is already in purchase #{existing.number}")
    adapter = adapter_for(channel, session=session)
    try:
        if kind == Channel.Kind.BRICKLINK:
            from apps.channels.adapters.bricklink import _numbered

            detail = adapter._call("GET", f"/orders/{ref}", label="/orders/{id}")
            items = adapter._call("GET", f"/orders/{ref}/items", label="/orders/{id}/items") or []
            order = adapter._order(detail, _numbered(items))
            seller = detail.get("seller_name", "")
        else:
            order = adapter.fetch_order(ref)
            raw = order.raw or {}
            seller = raw.get("store_name") or raw.get("seller_name") or raw.get("store_username") or ""
    except ChannelError as exc:
        raise OrderImportError(f"{LABELS[kind]} did not give order {ref}: {exc}") from None
    return order, seller


def sheet_rows(order) -> list[SheetRow]:
    """The order's items as sheet rows (price paid after any coupon), ready for table_import.match."""
    subtotal = order.subtotal or sum((l.unit_price * l.quantity for l in order.lines), Decimal(0))
    factor = (subtotal - order.discount) / subtotal if order.discount and subtotal else Decimal(1)
    rows = []
    for n, line in enumerate(order.lines, start=1):
        paid = (line.unit_price * factor).quantize(Decimal("0.0001"))
        rows.append(SheetRow(line=n, values={
            "type": line.item_type or "", "number": line.number or line.description or "?",
            "name": line.description or "", "color": str(line.color_id) if line.color_id is not None else "",
            "condition": line.condition or "", "completeness": line.completeness or "",
            "quantity": str(line.quantity), "paid": str(paid),
        }))
    return rows


def prepare(purchase: Purchase, kind: str, ref: str, order, seller: str, *, new: bool) -> int:
    """Fill the purchase from the order (a new purchase gets its details; an existing one adds the goods to its
    invoice) and add the shipping and charges as extra costs on the receipt about to come in. Returns that
    receipt's number."""
    from .models import Supplier

    receipt = (purchase.lines.aggregate(n=Max("receipt_no"))["n"] or 0) + 1
    goods = (order.subtotal or Decimal(0)) - (order.discount or Decimal(0))
    label = order_label(kind, order.ref)
    if new:
        if seller:
            purchase.supplier = Supplier.objects.get_or_create(name=seller[:200])[0]
        purchase.purchase_date = order.ordered_at.date() if order.ordered_at else purchase.purchase_date
        purchase.currency = order.currency or "EUR"
        purchase.supplier_order_no = label
        purchase.description = purchase.description or f"{label}{f' from {seller}' if seller else ''}"
        purchase.invoice_total = goods
    else:
        if (order.currency or "EUR") != purchase.currency:
            raise OrderImportError(f"{label} is in {order.currency}, this purchase in {purchase.currency}: "
                                   "start a new purchase for it")
        if purchase.invoice_total is not None:
            purchase.invoice_total += goods
        if not purchase.supplier_order_no:
            purchase.supplier_order_no = label
        else:
            purchase.notes = (purchase.notes + f"\nReceipt {receipt}: {label}").strip()
    purchase.save()
    charges = [(PurchaseCost.Kind.SHIPPING, "Shipping", order.shipping),
               (PurchaseCost.Kind.OTHER, "Insurance", order.insurance),
               (PurchaseCost.Kind.FEE, "Extra charges", order.surcharge)]
    for kind_, what, amount in charges:
        if amount and amount > 0:
            PurchaseCost.objects.create(purchase=purchase, kind=kind_, description=f"{what} ({label})"[:200],
                                        amount=amount, receipt_no=receipt)
    return receipt
