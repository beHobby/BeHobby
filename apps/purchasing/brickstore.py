"""Read a BrickStore file (.bsx) into a draft purchase.

A .bsx file is XML: <BrickStoreXML><Inventory><Item>...</Item></Inventory></BrickStoreXML>,
one <Item> per row with ItemID, ItemTypeID, ColorID, ItemName, Qty, Price, Condition,
SubCondition, Remarks, Comments and (newer BrickStore) Cost. Remarks is where the bin goes.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from defusedxml import ElementTree as ET
from django.db import transaction
from django.db.models import Max

from apps.catalog.models import CatalogItem, Color, ItemType

from .models import Purchase, PurchaseLine, Supplier

# BrickStore SubCondition -> our completeness (sets only)
SUBCONDITION = {"C": "C", "COMPLETE": "C", "I": "B", "INCOMPLETE": "B", "B": "B", "M": "S", "S": "S",
                "SEALED": "S", "MISB": "S"}


class BrickStoreError(ValueError):
    pass


@dataclass
class BsxRow:
    item_type: str
    number: str
    name: str
    color_id: int
    color_name: str
    quantity: int
    price: Decimal | None
    cost: Decimal | None
    condition: str
    completeness: str
    location: str
    comments: str
    section: str = ""  # part-outs: counterpart / extra / alternate (not included until ticked)


def _dec(text) -> Decimal | None:
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        raise BrickStoreError(f"Not a number: {text!r}") from None


def parse_bsx(data: bytes) -> list[BsxRow]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise BrickStoreError(f"Not a BrickStore file: {exc}") from None
    items = root.findall(".//Inventory/Item") or root.findall(".//Item")
    if not items:
        raise BrickStoreError("No items found in the file")
    rows = []
    for n, el in enumerate(items, 1):
        get = lambda tag: (el.findtext(tag) or "").strip()  # noqa: E731
        item_type = get("ItemTypeID").upper()
        if item_type not in ItemType.values:
            raise BrickStoreError(f"Row {n}: unknown item type {item_type!r}")
        number = get("ItemID")
        if not number:
            raise BrickStoreError(f"Row {n}: no item number")
        try:
            quantity = int(get("Qty") or 0)
            color_id = int(get("ColorID") or 0)
        except ValueError:
            raise BrickStoreError(f"Row {n} ({number}): quantity or colour is not a whole number") from None
        if quantity <= 0:
            continue  # BrickStore keeps empty rows; nothing to receive
        condition = get("Condition").upper()[:1] or "N"
        if condition not in ("N", "U"):
            raise BrickStoreError(f"Row {n} ({number}): unknown condition {condition!r}")
        completeness = SUBCONDITION.get(get("SubCondition").upper(), "") if item_type == ItemType.SET else ""
        rows.append(BsxRow(
            item_type=item_type, number=number, name=get("ItemName"), color_id=color_id,
            color_name=get("ColorName"), quantity=quantity, price=_dec(get("Price")), cost=_dec(get("Cost")),
            condition=condition, completeness=completeness, location=get("Remarks"), comments=get("Comments"),
        ))
    if not rows:
        raise BrickStoreError("The file has no rows with a quantity")
    return rows


@transaction.atomic
def draft_purchase_from_bsx(rows: list[BsxRow], *, supplier_name: str = "", purchase_date: date | None = None,
                            description: str = "", invoice_total: Decimal | None = None,
                            supplier_order_no: str = "", invoice_no: str = "") -> Purchase:
    """A draft purchase with one line per row (receipt 1; no rows: an empty purchase). Nothing is in stock yet."""
    supplier = Supplier.objects.get_or_create(name=supplier_name.strip())[0] if supplier_name.strip() else None
    number = (Purchase.objects.aggregate(n=Max("number"))["n"] or 0) + 1
    with_cost = all(r.cost is not None for r in rows)
    purchase = Purchase.objects.create(
        number=number, description=description, supplier=supplier, purchase_date=purchase_date,
        invoice_total=invoice_total, status=Purchase.Status.DRAFT,
        supplier_order_no=supplier_order_no[:100], invoice_no=invoice_no[:100],
        allocation_method=Purchase.AllocationMethod.MANUAL if with_cost or invoice_total is None
        else Purchase.AllocationMethod.PRICE,
    )
    add_receipt(purchase, rows)
    return purchase


def add_receipt(purchase: Purchase, rows: list[BsxRow], receipt_no: int | None = None) -> int:
    """Add the rows to the purchase as a new receipt (delivery), or to receipt `receipt_no`; returns its number.
    Nothing goes in stock."""
    receipt = receipt_no or (purchase.lines.aggregate(n=Max("receipt_no"))["n"] or 0) + 1
    if purchase.status == Purchase.Status.POSTED and rows:  # a late delivery: the purchase is open again
        purchase.status = Purchase.Status.PARTIAL
        purchase.save(update_fields=["status", "updated_at"])
    colors = {c.pk: c for c in Color.objects.all()}
    for r in rows:
        item, created = CatalogItem.objects.get_or_create(
            item_type=r.item_type, number=r.number, defaults={"name": r.name[:300]},
        )
        if not created and not item.name and r.name:
            item.name = r.name[:300]
            item.save(update_fields=["name"])
        color = colors.get(r.color_id)
        if color is None:
            color = colors[r.color_id] = Color.objects.create(id=r.color_id, name=r.color_name or f"Colour {r.color_id}")
        PurchaseLine.objects.create(
            purchase=purchase, receipt_no=receipt, item=item, color=color, condition=r.condition, completeness=r.completeness,
            quantity=r.quantity, price_paid=r.cost, sell_price=r.price, location_code=r.location[:100],
            comments=r.comments[:500], section=r.section, included=not r.section,
        )
    return receipt
