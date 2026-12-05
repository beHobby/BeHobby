"""Lines from a sheet: BeSync's Excel template, any .xlsx / .csv, or rows pasted from a sheet or an e-mail.

Columns are recognised by their header (English, Dutch, French, BrickLink / BrickStore / Bricqer names); without a
header row the template's order is assumed. Every row is matched to the catalogue and to a colour. What can't be
matched is never dropped: it comes back as a problem on its row, the person fixes it, and the fix is remembered
(ImportAlias) for the next import.
"""

import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from apps.catalog.models import CatalogItem, Color, ItemType

from .brickstore import SUBCONDITION, BsxRow
from .models import ImportAlias

# field -> header names (normalised: lower case, letters and digits only)
HEADERS = {
    "type": ["type", "itemtype", "itemtypeid", "soort"],
    "number": ["itemno", "item", "itemid", "itemnumber", "number", "no", "partno", "part", "partnumber", "setno",
               "set", "setnumber", "blid", "bricklinkid", "blitemno", "nummer", "artikel", "reference", "ref"],
    "name": ["name", "itemname", "naam", "nom"],
    "ean": ["ean", "gtin", "barcode", "ean13", "upc"],
    "color": ["colour", "color", "colourid", "colorid", "colourname", "colorname", "kleur", "couleur", "blcolor"],
    "condition": ["condition", "cond", "newused", "nu", "staat", "etat", "conditie"],
    "completeness": ["completeness", "subcondition", "complete", "volledigheid"],
    "quantity": ["qty", "quantity", "count", "pieces", "aantal", "quantite", "qte", "stuks"],
    "paid": ["paidperpiece", "paid", "cost", "unitcost", "purchaseprice", "pricepaid", "buyprice", "costprice",
             "aankoopprijs", "kostprijs", "prixdachat", "cout", "inkoopprijs"],
    "price": ["sellingprice", "price", "sellprice", "saleprice", "verkoopprijs", "prix", "prixdevente", "prijs"],
    "location": ["location", "bin", "remarks", "storage", "locatie", "emplacement", "bak"],
    "comments": ["comments", "comment", "description", "publicnote", "opmerking", "commentaire"],
}
TEMPLATE_COLUMNS = [
    ("type", "Type", "P part, S set, M minifig, G gear, B book, I instructions (empty: BeSync looks it up)"),
    ("number", "Item no.", "BrickLink number: 3001, 75367-1, sw0001a"),
    ("color", "Colour", "BrickLink colour id or name (11 or Black); empty for sets and minifigs"),
    ("condition", "Condition", "N new or U used"),
    ("completeness", "Completeness", "Sets: C complete, B incomplete, S sealed"),
    ("quantity", "Qty", "Pieces received"),
    ("paid", "Paid per piece", "Purchase currency, excl. VAT; empty: a share of the invoice"),
    ("price", "Selling price", "EUR incl. VAT, for new lots"),
    ("location", "Location", "Bin(s), e.g. A12 or A12, B3"),
    ("comments", "Comments", "Public description for a new lot"),
]
TYPE_WORDS = {"part": "P", "parts": "P", "onderdeel": "P", "set": "S", "sets": "S", "minifig": "M",
              "minifigure": "M", "minifigs": "M", "figure": "M", "gear": "G", "book": "B", "instructions": "I",
              "instruction": "I", "box": "O", "originalbox": "O", "catalog": "C"}
CONDITIONS = {"n": "N", "new": "N", "nieuw": "N", "neuf": "N", "neu": "N", "nib": "N", "misb": "N",
              "u": "U", "used": "U", "gebruikt": "U", "occasion": "U", "utilise": "U", "gebraucht": "U", "2ndhand": "U"}
COLOR_WORDS = {"lt": "light", "dk": "dark", "trans": "trans", "tr": "trans", "bl": "bluish", "med": "medium",
               "grey": "gray", "lbg": "lightbluishgray", "dbg": "darkbluishgray",
               # Dutch / French single words
               "zwart": "black", "wit": "white", "rood": "red", "geel": "yellow", "blauw": "blue", "groen": "green",
               "grijs": "gray", "licht": "light", "donker": "dark", "bruin": "brown", "oranje": "orange",
               "noir": "black", "blanc": "white", "rouge": "red", "jaune": "yellow", "bleu": "blue", "vert": "green",
               "marron": "brown"}
NO_COLOUR = {"S", "M", "I", "G", "B", "O", "C"}


SECTION_KEYS = ("counterpart", "extra", "alternate")


class SheetError(ValueError):
    pass


@dataclass
class SheetRow:
    line: int  # row number in the sheet, for messages
    values: dict  # field -> text as written
    row: BsxRow | None = None
    problems: list[str] = field(default_factory=list)
    item_problem: bool = False
    color_problem: bool = False
    condition: str = ""  # read so far, also on a row with a problem (for the check page)
    paid: Decimal | None = None
    price: Decimal | None = None


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


# --- Reading --------------------------------------------------------------------------------------------------------

def read_table(name: str, data: bytes) -> list[list[str]]:
    """The cells of an .xlsx (first sheet, or 'Lines'), .csv or pasted text, as text."""
    if name.lower().endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        try:
            from openpyxl import load_workbook

            book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:  # noqa: BLE001 - any broken file
            raise SheetError(f"This Excel file can't be read ({exc.__class__.__name__})") from None
        sheet = book["Lines"] if "Lines" in book.sheetnames else book.worksheets[0]
        rows = [[_cell(v) for v in row] for row in sheet.iter_rows(values_only=True)]
        book.close()
        return [r for r in rows if any(c.strip() for c in r)]
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return read_text(data.decode(enc))
        except UnicodeDecodeError:
            continue
    raise SheetError("This file is not a sheet BeSync can read: use .xlsx, .csv or BrickStore .bsx")


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def read_text(text: str) -> list[list[str]]:
    """Pasted rows or a CSV: tab, semicolon or comma separated."""
    lines = [l for l in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if l.strip()]
    if not lines:
        return []
    sample = "\n".join(lines[:20])
    delimiter = max(["\t", ";", ","], key=lambda d: (sample.count(d) > 0, sample.count(d) if d != "," else 0))
    if sample.count(delimiter) == 0:
        delimiter = None
    if delimiter is None:  # one column per run of 2+ spaces, e.g. copied from an e-mail
        return [re.split(r"\s{2,}", l.strip()) for l in lines]
    return [[c.strip() for c in row] for row in csv.reader(lines, delimiter=delimiter)]


def columns(header: list[str]) -> dict[str, int] | None:
    """field -> column index when this looks like a header row, else None."""
    found = {}
    for i, text in enumerate(header):
        key = _norm(text)
        for fld, names in HEADERS.items():
            if key in names and fld not in found:
                found[fld] = i
                break
    return found if "number" in found and len(found) >= 2 else None


def rows_from_table(table: list[list[str]]) -> list[SheetRow]:
    if not table:
        raise SheetError("No rows found")
    cols = columns(table[0])
    start = 1
    if cols is None:  # no header: the template's order
        cols, start = {f: i for i, (f, _, _) in enumerate(TEMPLATE_COLUMNS)}, 0
        if table[0] and len(table[0]) >= 2 and not re.match(r"^[A-Za-z]{1,12}$", table[0][0] or "x"):
            cols = {f: i for i, (f, _, _) in enumerate(TEMPLATE_COLUMNS[1:])}  # pasted without the Type column
    out = []
    for n, cells in enumerate(table[start:], start=start + 1):
        values = {f: (cells[i] if i < len(cells) else "").strip() for f, i in cols.items()}
        if not values.get("number"):
            continue
        out.append(SheetRow(line=n, values=values))
    if not out:
        raise SheetError("No rows with an item number found")
    return out


# --- Matching -------------------------------------------------------------------------------------------------------

def _dec(text, what, problems) -> Decimal | None:
    text = re.sub(r"[€$£\s]|EUR|USD|GBP", "", str(text or ""), flags=re.I)
    if not text:
        return None
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    else:
        text = text.replace(",", ".")
    try:
        value = Decimal(text)
    except InvalidOperation:
        problems.append(f"{what} {text!r} is not a number")
        return None
    if value < 0:
        problems.append(f"{what} can't be negative")
        return None
    return value


def find_item(item_type: str, number: str) -> CatalogItem | None:
    number = number.strip()
    alias = ImportAlias.objects.filter(kind=ImportAlias.Kind.ITEM, text=f"{item_type}:{number}".lower()).first()
    if alias:
        return alias.item
    if not item_type and re.match(r"^[SPMIGBOC]\d", number):  # SKU style: S75367-1, P3001
        item_type, number = number[0], number[1:]
    qs = CatalogItem.objects.filter(number__iexact=number)
    if item_type:
        qs = qs.filter(item_type=item_type)
    order = "PMSGBIOC"
    found = sorted(qs, key=lambda i: order.index(i.item_type) if i.item_type in order else 9)
    if found:
        return found[0]
    if "-" not in number and item_type in ("", "S", "G", "I", "O"):
        return find_item(item_type, f"{number}-1")
    return None


_colours = None


def find_color(text: str) -> Color | None:
    global _colours
    text = (text or "").strip()
    if text.isdigit():
        return Color.objects.filter(pk=int(text)).first()
    alias = ImportAlias.objects.filter(kind=ImportAlias.Kind.COLOR, text=text.lower()).select_related("color").first()
    if alias:
        return alias.color
    if _colours is None or len(_colours) != Color.objects.count():
        _colours = {_norm(c.name): c for c in Color.objects.all()}
    key = _norm(text)
    if key in _colours:
        return _colours[key]
    words = re.findall(r"[a-z]+", text.lower())
    key = "".join(COLOR_WORDS.get(w, w) for w in words)
    return _colours.get(key) or _colours.get(key.replace("grey", "gray"))


def match(rows: list[SheetRow], default_condition: str = "U") -> list[SheetRow]:
    """Fill row.row (ready for a receipt) or row.problems for every sheet row."""
    for r in rows:
        v, problems = r.values, []
        t = v.get("type", "").strip()
        item_type = t.upper() if len(t) == 1 and t.upper() in ItemType.values else TYPE_WORDS.get(_norm(t), "")
        if t and not item_type:
            problems.append(f"Unknown type {t!r}")
        item = None
        ean = v.get("ean", "").strip() or (v["number"] if re.fullmatch(r"\d{12,14}", v["number"].strip()) else "")
        if ean:
            item = CatalogItem.objects.filter(ean=ean.lstrip("0") or ean).first() or \
                CatalogItem.objects.filter(ean=ean).first()
        if item is None:
            item = find_item(item_type, v["number"])
        if item is None:
            r.item_problem = True
            problems.append(f"{v['number']} is not in the BrickLink catalogue" + (f" as {t}" if t else ""))
        color = None
        ctext = v.get("color", "")
        if item is not None and item.item_type in NO_COLOUR and ctext.strip() in ("", "0"):
            color = Color.objects.filter(pk=0).first() or Color.objects.create(id=0, name="(Not Applicable)")
        elif not ctext:
            r.color_problem = True
            problems.append("No colour")
        else:
            color = find_color(ctext)
            if color is None:
                r.color_problem = True
                problems.append(f"Unknown colour {ctext!r}")
        c = v.get("condition", "")
        condition = CONDITIONS.get(_norm(c), "") if c else default_condition
        if not condition:
            problems.append(f"Condition {c!r}: use N or U")
        qty = _dec(v.get("quantity", ""), "Qty", problems)
        if qty is None and not v.get("quantity"):
            problems.append("No quantity")
        elif qty is not None and (qty != qty.to_integral_value() or qty <= 0):
            problems.append(f"Qty {v.get('quantity')!r} is not a whole number above 0")
            qty = None
        paid = _dec(v.get("paid", ""), "Paid per piece", problems)
        price = _dec(v.get("price", ""), "Selling price", problems)
        comp = SUBCONDITION.get(v.get("completeness", "").strip().upper(), "")
        r.problems, r.condition, r.paid, r.price = problems, condition, paid, price
        if not problems:
            r.row = BsxRow(item_type=item.item_type, number=item.number, name=item.name or v.get("name", ""),
                           color_id=color.pk, color_name=color.name, quantity=int(qty), price=price, cost=paid,
                           condition=condition, completeness=comp if item.item_type == "S" else "",
                           location=v.get("location", ""), comments=v.get("comments", ""),
                           section=v.get("section", "") if v.get("section", "") in SECTION_KEYS else "")
    return rows


def remember(row: SheetRow, *, color: Color | None = None, item: CatalogItem | None = None) -> None:
    """A fix the person made on a row, kept for the next import."""
    if color is not None and row.values.get("color") and not row.values["color"].strip().isdigit():
        ImportAlias.objects.update_or_create(kind=ImportAlias.Kind.COLOR, text=row.values["color"].strip().lower()[:200],
                                             defaults={"color": color})
    if item is not None:
        text = f"{row.values.get('type', '').strip()}:{row.values['number'].strip()}".lower()[:200]
        ImportAlias.objects.update_or_create(kind=ImportAlias.Kind.ITEM, text=text, defaults={"item": item})


# --- The template ---------------------------------------------------------------------------------------------------

def template_xlsx() -> bytes:
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    sheet = book.active
    sheet.title = "Lines"
    yellow = PatternFill("solid", fgColor="FFC21A")
    for i, (_, title, help_text) in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = sheet.cell(row=1, column=i, value=title)
        cell.font, cell.fill, cell.comment = Font(bold=True), yellow, Comment(help_text, "BeSync")
        sheet.column_dimensions[cell.column_letter].width = max(12, len(title) + 4)
    examples = [["P", "3001", "Black", "U", "", 50, 0.02, 0.09, "A12", ""],
                ["S", "75367-1", "", "N", "S", 1, 450, 649.99, "SET-3", ""],
                ["M", "sw0001a", "", "U", "", 2, "", 14.99, "", "With lightsaber"]]
    for r, values in enumerate(examples, start=2):
        for c, value in enumerate(values, start=1):
            sheet.cell(row=r, column=c, value=value).font = Font(italic=True, color="888888")
    sheet.freeze_panes = "A2"
    cond = DataValidation(type="list", formula1='"N,U"', allow_blank=True)
    sheet.add_data_validation(cond)
    cond.add("D2:D5000")
    help_sheet = book.create_sheet("How to")
    help_sheet["A1"] = "BeSync purchase lines"
    help_sheet["A1"].font = Font(bold=True, size=14)
    lines = ["Fill one row per item on the Lines sheet and delete the grey example rows.",
             "Upload the file on a purchase (Add a receipt) or in Inventory › Add stock.",
             "Only Item no. and Qty are needed; everything else can be filled in BeSync too.",
             "What BeSync can't match is shown in orange; your fix is remembered for the next import.", ""]
    lines += [f"{title}: {help_text}" for _, title, help_text in TEMPLATE_COLUMNS]
    for i, text in enumerate(lines, start=3):
        help_sheet.cell(row=i, column=1, value=text)
    help_sheet.column_dimensions["A"].width = 110
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
