"""Inventory export: the lots of the Inventory list (with its filters) as a spreadsheet, a BrickLink XML
(mass upload / update) or a BrickStore file. The backups use the same writers."""

import csv
import io
from decimal import Decimal
from xml.etree import ElementTree as ET

from apps.catalog.models import ItemType
from apps.core.vat import excl_vat

from .models import LotLocation

FORMATS = [
    ("excel", "Excel (CSV)", "Opens straight in Excel with Belgian/European settings: ; between columns, decimal comma."),
    ("csv", "CSV", "Standard CSV: , between columns, decimal point. For Google Sheets, scripts and other tools."),
    ("bricklink", "BrickLink XML", "BrickLink › Upload (mass upload) or Update inventory. Prices incl. VAT, bins in Remarks."),
    ("bsx", "BrickStore (.bsx)", "Opens in BrickStore with prices, costs, bins and comments."),
]
TYPE_NAMES = dict(ItemType.choices)
HEADER = ["Lot", "Type", "Item no.", "Name", "Colour ID", "Colour", "Condition", "Completeness", "Qty",
          "Price incl. VAT", "Price excl. VAT", "Sale %", "Bulk", "Min price", "Price locked", "Listed", "Location",
          "Comments", "Remarks", "Avg cost excl. VAT", "Cost value excl. VAT", "Stock value incl. VAT",
          "Smart price", "6m avg", "STR %", "Managed by", "Added"]


def _rows(lots):
    """The lots with their locations and average cost (one query for the locations)."""
    lots = list(lots)
    codes = {}
    for lot_id, code in (LotLocation.objects.filter(lot__in=[lot.pk for lot in lots])
                         .order_by("-is_primary", "location__code").values_list("lot_id", "location__code")):
        codes.setdefault(lot_id, []).append(code)
    for lot in lots:
        lot.codes = codes.get(lot.pk, [])
        lot.avg_cost = lot.cost_value / lot.qty if lot.qty and lot.cost_value is not None else None
    return lots


def _num(value, places, comma) -> str:
    if value is None:
        return ""
    text = f"{Decimal(value):.{places}f}"
    return text.replace(".", ",") if comma else text


def table(lots, excel: bool = False) -> bytes:
    """A spreadsheet of the lots. `excel`: ; and decimal comma with a BOM, so Excel opens it as columns."""
    out = io.StringIO()
    w = csv.writer(out, delimiter=";" if excel else ",")
    w.writerow(HEADER)
    for lot in _rows(lots):
        n = lambda v, p=2: _num(v, p, excel)
        w.writerow([
            lot.pk, TYPE_NAMES.get(lot.item.item_type, lot.item.item_type), lot.item.number, lot.item.name,
            lot.color_id, lot.color.name, "New" if lot.condition == "N" else "Used", lot.get_completeness_display(),
            lot.qty, n(lot.price), n(excl_vat(lot.price), 4), n(lot.sale_percent), lot.bulk, n(lot.min_price),
            "yes" if lot.price_locked else "", "yes" if lot.is_listed else "stockroom", " ".join(lot.codes),
            lot.comments, lot.remarks, n(lot.avg_cost, 4), n(lot.cost_value), n(lot.qty * lot.price),
            n(lot.smart_price), n(lot.guide_avg, 4), "" if lot.guide_str is None else lot.guide_str,
            lot.get_managed_by_display(), lot.created_at.date().isoformat(),
        ])
    text = out.getvalue()
    return ("﻿" + text).encode("utf-8") if excel else text.encode("utf-8")


def _xml(root) -> bytes:
    ET.indent(root, space=" ")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")).encode("utf-8")


def bricklink_xml(lots) -> bytes:
    """BrickLink's XML for Upload / Update inventory (sold-out lots left out: BrickLink wants a quantity)."""
    root = ET.Element("INVENTORY")
    for lot in _rows(lots):
        if not lot.qty:
            continue
        item = ET.SubElement(root, "ITEM")
        fields = [("ITEMTYPE", lot.item.item_type), ("ITEMID", lot.item.number), ("COLOR", lot.color_id),
                  ("PRICE", f"{lot.price:.3f}"), ("QTY", lot.qty), ("CONDITION", lot.condition)]
        if lot.item.item_type == ItemType.SET and lot.completeness:
            fields.append(("SUBCONDITION", lot.completeness))
        if lot.comments:
            fields.append(("DESCRIPTION", lot.comments))
        if lot.codes:
            fields.append(("REMARKS", " ".join(lot.codes)))
        if lot.bulk > 1:
            fields.append(("BULK", lot.bulk))
        if lot.sale_percent:
            fields.append(("SALE", int(lot.sale_percent)))
        if not lot.is_listed:
            fields.append(("STOCKROOM", "Y"))
        for tag, value in fields:
            ET.SubElement(item, tag).text = str(value)
    return _xml(root)


def bsx(lots) -> bytes:
    """A BrickStore file (BrickStore reads it back, and so does BeSync's Add stock)."""
    root = ET.Element("BrickStoreXML")
    inv = ET.SubElement(root, "Inventory")
    for lot in _rows(lots):
        item = ET.SubElement(inv, "Item")
        fields = [("ItemID", lot.item.number), ("ItemTypeID", lot.item.item_type), ("ColorID", lot.color_id),
                  ("ItemName", lot.item.name), ("ItemTypeName", TYPE_NAMES.get(lot.item.item_type, "")),
                  ("ColorName", lot.color.name), ("Qty", lot.qty), ("Price", f"{lot.price:.3f}"),
                  ("Condition", lot.condition)]
        if lot.item.item_type == ItemType.SET and lot.completeness:
            fields.append(("SubCondition", {"C": "C", "B": "I", "S": "M"}.get(lot.completeness, "")))
        fields += [("Remarks", " ".join(lot.codes)), ("Comments", lot.comments)]
        if lot.avg_cost is not None:
            fields.append(("Cost", f"{lot.avg_cost:.4f}"))
        if lot.bulk > 1:
            fields.append(("Bulk", lot.bulk))
        if lot.sale_percent:
            fields.append(("Sale", int(lot.sale_percent)))
        if not lot.is_listed:
            fields.append(("Stockroom", "A"))
        for tag, value in fields:
            ET.SubElement(item, tag).text = str(value)
    return _xml(root)


def render(fmt: str, lots) -> tuple[bytes, str, str]:
    """(content, media type, file extension)."""
    if fmt == "excel":
        return table(lots, excel=True), "text/csv; charset=utf-8", "csv"
    if fmt == "bricklink":
        return bricklink_xml(lots), "application/xml", "xml"
    if fmt == "bsx":
        return bsx(lots), "application/xml", "bsx"
    return table(lots), "text/csv; charset=utf-8", "csv"
