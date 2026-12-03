"""The Inventory list's columns: which exist, which a user shows, and in what order (like Bricqer's
"Customize the view"). Each user's choice is kept in their preferences, so it follows them to every device."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    help: str
    sort: str = ""  # the browse.SORTS key this column's header sorts on; empty = not sortable
    num: bool = False  # right-aligned number
    vat: str = ""  # "incl" / "excl": small VAT note under the header


COLUMNS = [
    Column("picture", "Picture", "Picture of the item."),
    Column("item", "Item", "Name and item number together.", "item"),
    Column("number", "Item no.", "The BrickLink item number only.", "item"),
    Column("name", "Description", "The item's name only.", "name"),
    Column("color", "Colour", "Colour of the item.", "color"),
    Column("cond", "Cond.", "New or used, and for sets how complete.", "cond"),
    Column("location", "Location", "Where the lot is stored.", "location"),
    Column("comment", "Comment", "The comment buyers see, such as a description of the condition."),
    Column("remarks", "Remarks", "Your private note."),
    Column("bulk", "Bulk", "Buyers can only buy in multiples of the bulk quantity.", "bulk", num=True),
    Column("sale", "Sale %", "The lot's sale percentage.", "sale", num=True),
    Column("qty", "Your qty", "Pieces in stock.", "qty", num=True),
    Column("price", "Price", "Your price per piece, what the buyer pays.", "price", num=True, vat="incl"),
    Column("smart", "Smart price", "What the price formula would ask, and how far that is from your price "
           "(sorts on that difference).", "smart_diff", num=True, vat="incl"),
    Column("avg6m", "6m avg", "Price guide: 6-month sold average in the price formula's market.", "avg6m", num=True),
    Column("str", "STR", "Price guide: 6-month sell-through rate (sold / (sold + for sale now)).", "str", num=True),
    Column("cost", "Avg cost", "Average FIFO cost of the pieces in stock.", "cost", num=True, vat="excl"),
    Column("markup", "On cost", "Profit on the price excl. VAT, as a % of the cost.", "markup", num=True),
    Column("profit", "Profit", "Profit per piece excl. VAT: price excl. VAT minus the average cost.", num=True),
    Column("value", "Stock value", "Pieces in stock × price.", "value", num=True, vat="incl"),
    Column("price_updated", "Price updated", "Date the price last changed.", "price_updated"),
    Column("last_sold", "Last sold", "Date of the last order with this lot.", "last_sold"),
    Column("sold_days", "Last sold (days)", "How many days ago this lot was last ordered.", "sold_days", num=True),
    Column("sold_qty", "Sold qty", "Pieces of this lot ordered in the last 6 months.", "sold_qty", num=True),
    Column("added", "Added", "When the lot was created.", "new"),
]
BY_KEY = {c.key: c for c in COLUMNS}
DEFAULT = ["picture", "item", "color", "cond", "location", "qty", "price", "smart", "cost", "markup"]
# Columns whose numbers come from other tables: only worked out when shown.
NEEDS = {"smart": "smart", "avg6m": "smart", "str": "smart",
         "price_updated": "price_updated", "last_sold": "sales", "sold_days": "sales", "sold_qty": "sales"}


def clean(keys) -> list[str]:
    """Known keys only, each once, in the given order; never empty."""
    out = []
    for k in keys or []:
        if k in BY_KEY and k not in out:
            out.append(k)
    return out or list(DEFAULT)


def for_user(prefs) -> list[Column]:
    return [BY_KEY[k] for k in clean(getattr(prefs, "inventory_columns", None))]


def chooser(shown: list[Column]) -> list[tuple[Column, bool]]:
    """Every column for the Customize dialog: the shown ones first in their order, then the hidden ones."""
    keys = [c.key for c in shown]
    return [(c, True) for c in shown] + [(c, False) for c in COLUMNS if c.key not in keys]
