"""Queries behind the Inventory pages: the lot list with its filters, and the totals above it."""

import re
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, NullIf

from apps.catalog.models import ItemType
from apps.core import vat

from .models import Lot, LotLocation, StockBatch

STOCK_FILTERS = [("in", "In stock"), ("out", "Sold out"), ("all", "All")]
SORTS = [("item", "Item number"), ("name", "Name"), ("color", "Colour"), ("cond", "Condition"), ("location", "Location"),
         ("qty", "Pieces"), ("price", "Price"), ("cost", "Average cost"), ("markup", "On cost"),
         ("value", "Stock value"), ("new", "Newest")]
# The direction a column sorts in on the first click: numbers biggest first, text A to Z.
DESC_FIRST = {"qty", "price", "cost", "markup", "value", "new"}
SKU = re.compile(r"^([SPMIGBOC])(\d.*)$", re.IGNORECASE)
MONEY = DecimalField(max_digits=14, decimal_places=4)


@dataclass
class Filters:
    q: str = ""
    type: str = ""
    condition: str = ""
    location: str = ""
    stock: str = "in"
    listed: str = ""  # "" all, "listed", "stockroom"
    managed: str = ""  # "" all, "own", "bricqer"
    sort: str = "item"
    dir: str = ""  # "asc" / "desc"; empty = the column's usual direction
    color: int | None = None  # BrickLink colour id
    category: int | None = None  # BrickLink category id (its sub-categories too)
    qmin: int | None = None
    qmax: int | None = None
    bulk: str = ""  # "" any, "yes" bulk > 1, "no"
    pmin: Decimal | None = None
    pmax: Decimal | None = None
    sale: str = ""  # "" any, "yes", "no"
    locked: str = ""  # "" any, "yes", "no"
    purchase: int | None = None  # purchase number
    note: str = ""  # text in the public comments or the private remarks
    has_note: str = ""  # "" any, "yes", "no"

    @classmethod
    def from_request(cls, get) -> "Filters":
        def pick(name, allowed, default=""):
            value = get.get(name, default)
            return value if value in allowed else default

        return cls(
            q=get.get("q", "").strip()[:100],
            type=pick("type", ItemType.values),
            condition=pick("condition", ("N", "U")),
            location=get.get("location", "").strip()[:40],
            stock=pick("stock", dict(STOCK_FILTERS), "in"),
            listed=pick("listed", ("listed", "stockroom")),
            managed=pick("managed", ("own", "bricqer")),
            sort=pick("sort", dict(SORTS), "item"),
            dir=pick("dir", ("asc", "desc")),
            color=_int(get.get("color")),
            category=_int(get.get("category")),
            qmin=_int(get.get("qmin")),
            qmax=_int(get.get("qmax")),
            bulk=pick("bulk", ("yes", "no")),
            pmin=_dec(get.get("pmin")),
            pmax=_dec(get.get("pmax")),
            sale=pick("sale", ("yes", "no")),
            locked=pick("locked", ("yes", "no")),
            purchase=_int(get.get("purchase")),
            note=get.get("note", "").strip()[:100],
            has_note=pick("has_note", ("yes", "no")),
        )

    @property
    def active(self) -> bool:
        return any([self.q, self.type, self.condition, self.location, self.stock != "in", self.listed, self.managed,
                    self.color is not None, self.category, self.qty_active, self.price_active, self.purchase,
                    self.note_active])

    @property
    def desc(self) -> bool:
        return self.dir == "desc" if self.dir else self.sort in DESC_FIRST

    @property
    def qty_active(self) -> bool:
        return self.qmin is not None or self.qmax is not None or bool(self.bulk)

    @property
    def price_active(self) -> bool:
        return self.pmin is not None or self.pmax is not None or bool(self.sale or self.locked)

    @property
    def note_active(self) -> bool:
        return bool(self.note or self.has_note)


def _int(text) -> int | None:
    text = str(text or "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def _dec(text) -> Decimal | None:
    text = str(text or "").strip().replace("€", "").replace(",", ".")
    try:
        value = Decimal(text) if text else None
    except ArithmeticError:
        return None
    return value if value is not None and value.is_finite() and 0 <= value < 10**8 else None


def _search(qs, text: str):
    """Every word must match the item number, name, colour or a location ('3001 red', 'P3001', 'A12')."""
    for word in text.split():
        cond = (Q(item__number__istartswith=word) | Q(item__name__icontains=word) | Q(color__name__icontains=word)
                | Q(locations__code__iexact=word))
        m = SKU.match(word)
        if m:
            cond |= Q(item__item_type=m.group(1).upper(), item__number__iexact=m.group(2))
        if word.isdigit():
            cond |= Q(pk=int(word))
        qs = qs.filter(cond)
    return qs


def lots(f: Filters):
    qs = Lot.objects.exclude(status=Lot.Status.ARCHIVED)
    if f.q:
        qs = _search(qs, f.q)
    if f.type:
        qs = qs.filter(item__item_type=f.type)
    if f.condition:
        qs = qs.filter(condition=f.condition)
    if f.location:
        qs = qs.filter(locations__code__istartswith=f.location)
    if f.listed:
        qs = qs.filter(is_listed=f.listed == "listed")
    if f.managed:
        qs = qs.filter(managed_by=f.managed)
    if f.color is not None:
        qs = qs.filter(color_id=f.color)
    if f.category:
        qs = qs.filter(Q(item__category_id=f.category) | Q(item__category__parent_id=f.category))
    if f.bulk:
        qs = qs.filter(bulk__gt=1) if f.bulk == "yes" else qs.filter(bulk__lte=1)
    if f.pmin is not None:
        qs = qs.filter(price__gte=f.pmin)
    if f.pmax is not None:
        qs = qs.filter(price__lte=f.pmax)
    if f.sale:
        qs = qs.filter(sale_percent__gt=0) if f.sale == "yes" else qs.filter(sale_percent=0)
    if f.locked:
        qs = qs.filter(price_locked=f.locked == "yes")
    if f.purchase:
        qs = qs.filter(pk__in=StockBatch.objects.filter(purchase_line__purchase__number=f.purchase).values("lot_id"))
    for word in f.note.split():
        qs = qs.filter(Q(comments__icontains=word) | Q(remarks__icontains=word))
    if f.has_note == "yes":
        qs = qs.exclude(comments="", remarks="")
    elif f.has_note == "no":
        qs = qs.filter(comments="", remarks="")
    if f.q or f.location:
        qs = Lot.objects.filter(pk__in=qs.values("pk"))  # the location join can repeat a lot; one row each
    qs = qs.annotate(
        qty=Coalesce(Sum("batches__quantity_remaining"), 0),
        cost_value=Sum(ExpressionWrapper(F("batches__quantity_remaining") * F("batches__unit_cost"), output_field=MONEY)),
    )
    if f.stock == "in":
        qs = qs.filter(qty__gt=0)
    elif f.stock == "out":
        qs = qs.filter(qty=0)
    if f.qmin is not None:
        qs = qs.filter(qty__gte=f.qmin)
    if f.qmax is not None:
        qs = qs.filter(qty__lte=f.qmax)
    key = {
        "item": ["item__item_type", "item__number"],
        "name": ["item__name"],
        "color": ["color__name"],
        "cond": ["condition"],
        "location": ["first_location"],
        "qty": ["qty"],
        "price": ["price"],
        "cost": ["avg_cost"],
        "markup": ["markup"],
        "value": ["sell_value"],
        "new": ["created_at"],
    }[f.sort]
    if f.sort == "value":
        qs = qs.annotate(sell_value=ExpressionWrapper(F("qty") * F("price"), output_field=MONEY))
    if f.sort == "location":
        # A subquery, not a join: a second location would double the summed quantities.
        qs = qs.annotate(first_location=Subquery(
            LotLocation.objects.filter(lot=OuterRef("pk")).order_by("location__code").values("location__code")[:1]))
    if f.sort in ("cost", "markup"):
        qs = qs.annotate(avg_cost=ExpressionWrapper(F("cost_value") / NullIf(F("qty"), 0), output_field=MONEY))
    if f.sort == "markup":
        net = ExpressionWrapper(F("price") / Value(vat.factor()), output_field=MONEY)
        qs = qs.annotate(markup=ExpressionWrapper((net - F("avg_cost")) / NullIf(F("avg_cost"), 0), output_field=MONEY))
    # Lots without a value (no location, no cost) always come last; ties keep the item order.
    order = [F(k).desc(nulls_last=True) if f.desc else F(k).asc(nulls_last=True) for k in key]
    order += [k for k in ("item__item_type", "item__number", "color__name", "condition", "pk") if k not in key]
    return qs.select_related("item", "color").order_by(*order)


def type_counts(f: Filters) -> dict[str, int]:
    """Lots per item type with every filter applied except the type itself (for the tabs above the list)."""
    return dict(Counter(t for t in lots(replace(f, type="")).values_list("item__item_type", flat=True)))


def color_counts(f: Filters) -> list[dict]:
    """Colours of the lots matching every filter except the colour itself, with how many lots each."""
    ids = lots(replace(f, color=None, sort="item")).order_by().values("pk")
    return list(Lot.objects.filter(pk__in=ids).values("color_id", "color__name", "color__rgb")
                .annotate(n=Count("id")).order_by("color__name"))


def category_counts(f: Filters) -> list[dict]:
    """Categories of the lots matching every filter except the category itself, with how many lots each."""
    ids = lots(replace(f, category=None, sort="item")).order_by().values("pk")
    return list(Lot.objects.filter(pk__in=ids, item__category__isnull=False)
                .values("item__category_id", "item__category__name").annotate(n=Count("id"))
                .order_by("item__category__name"))


def purchase_choices(f: Filters) -> list[dict]:
    """Purchases that still have stock in the lots matching every filter except the purchase, newest first."""
    ids = lots(replace(f, purchase=None, sort="item")).order_by().values("pk")
    return list(StockBatch.objects.filter(lot__in=ids, purchase_line__isnull=False)
                .values("purchase_line__purchase__number", "purchase_line__purchase__description",
                        "purchase_line__purchase__supplier__name", "purchase_line__purchase__purchase_date")
                .annotate(n=Count("lot", distinct=True)).order_by("-purchase_line__purchase__number"))


@dataclass
class Totals:
    lots: int
    units: int
    sell_value: Decimal
    cost_value: Decimal
    units_without_cost: int


def totals(lot_qs) -> Totals:
    batches = StockBatch.objects.filter(lot__in=lot_qs.values("pk"), quantity_remaining__gt=0)
    agg = batches.aggregate(
        units=Coalesce(Sum("quantity_remaining"), 0),
        sell=Coalesce(Sum(ExpressionWrapper(F("quantity_remaining") * F("lot__price"), output_field=MONEY)),
                      Value(Decimal(0)), output_field=MONEY),
        cost=Coalesce(Sum(ExpressionWrapper(F("quantity_remaining") * F("unit_cost"), output_field=MONEY)),
                      Value(Decimal(0)), output_field=MONEY),
        no_cost=Coalesce(Sum("quantity_remaining", filter=Q(unit_cost__isnull=True)), 0),
    )
    return Totals(lots=lot_qs.count(), units=agg["units"], sell_value=agg["sell"], cost_value=agg["cost"],
                  units_without_cost=agg["no_cost"])
