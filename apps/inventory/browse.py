"""Queries behind the Inventory pages: the lot list with its filters, and the totals above it."""

import re
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from apps.catalog.models import ItemType

from .models import Lot, LotLocation, StockBatch

STOCK_FILTERS = [("in", "In stock"), ("out", "Sold out"), ("all", "All")]
SORTS = [("item", "Item number"), ("qty", "Most pieces"), ("value", "Highest stock value"),
         ("price", "Highest price"), ("location", "Location"), ("new", "Newest first")]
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
        )

    @property
    def active(self) -> bool:
        return any([self.q, self.type, self.condition, self.location, self.stock != "in", self.listed, self.managed])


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
    order = {
        "item": ["item__item_type", "item__number", "color__name", "condition"],
        "qty": ["-qty", "item__number"],
        "value": [F("sell_value").desc(nulls_last=True), "item__number"],
        "price": ["-price", "item__number"],
        "location": [F("first_location").asc(nulls_last=True), "item__number"],
        "new": ["-created_at"],
    }[f.sort]
    if f.sort == "value":
        qs = qs.annotate(sell_value=ExpressionWrapper(F("qty") * F("price"), output_field=MONEY))
    if f.sort == "location":
        # A subquery, not a join: a second location would double the summed quantities.
        qs = qs.annotate(first_location=Subquery(
            LotLocation.objects.filter(lot=OuterRef("pk")).order_by("location__code").values("location__code")[:1]))
    return qs.select_related("item", "color").order_by(*order)


def type_counts(f: Filters) -> dict[str, int]:
    """Lots per item type with every filter applied except the type itself (for the tabs above the list)."""
    return dict(Counter(t for t in lots(replace(f, type="")).values_list("item__item_type", flat=True)))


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
