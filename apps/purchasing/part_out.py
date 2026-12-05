"""Part-outs: take sets apart, from one purchase or many, and bring their parts in as a purchase of their own.

Sets can come from stock (any purchase, each with its own cost) or still wait on an open purchase (they go in stock
and straight out again). The sets leave stock with a PART_OUT movement and are remembered as PartOutSource rows.
The part-out purchase's goods total is what the sets cost, so the usual cost spread (by selling price by default)
gives every part its fair share; pieces from several sets end up in the same bins, so they get one cost per part.
The parts list comes from BrickLink's set inventory (subsets), kept in CatalogInventory so a set costs one call once.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Max, Q

from apps.catalog.models import CatalogInventory, CatalogItem, Color, ItemType
from apps.inventory.models import StockBatch, StockMovement

from .models import PartOutSource, Purchase, PurchaseLine
from .table_import import SheetRow

PARTABLE = (ItemType.SET, ItemType.MINIFIG, ItemType.GEAR)


class PartOutError(Exception):
    pass


@dataclass
class Pick:
    """A set to part out: `quantity` from a stock batch or from a line still waiting on a purchase."""

    quantity: int
    batch: StockBatch | None = None
    line: PurchaseLine | None = None

    @property
    def item(self):
        return self.batch.lot.item if self.batch else self.line.item

    @property
    def condition(self) -> str:
        return self.batch.lot.condition if self.batch else self.line.condition


# --- What can be parted out ----------------------------------------------------------------------------------------

def in_stock(query: str = ""):
    """Set batches with units left, oldest first, with their lot, item and purchase."""
    qs = (StockBatch.objects.filter(quantity_remaining__gt=0, lot__item__item_type__in=PARTABLE)
          .select_related("lot__item", "lot__color", "purchase_line__purchase__supplier")
          .order_by("lot__item__number", "received_at", "id"))
    return _search(qs, query, "lot__item")


def waiting(query: str = ""):
    """Set lines on open purchases that are not in stock yet."""
    qs = (PurchaseLine.objects.filter(stock_batch__isnull=True, included=True, item__item_type__in=PARTABLE,
                                      purchase__status__in=[Purchase.Status.DRAFT, Purchase.Status.PARTIAL])
          .select_related("item", "purchase__supplier").order_by("item__number", "purchase__number", "id"))
    return _search(qs, query, "item")


def _search(qs, query, item):
    for word in (query or "").split():
        qs = qs.filter(Q(**{f"{item}__number__icontains": word}) | Q(**{f"{item}__name__icontains": word}))
    return qs


# --- Set inventories -----------------------------------------------------------------------------------------------

def inventory(item: CatalogItem, adapter=None) -> list[CatalogInventory]:
    """What the set (or minifig) contains, from the cache or BrickLink (one call, then kept)."""
    rows = list(item.contents.select_related("child", "color"))
    if rows:
        return rows
    from apps.channels import market

    try:
        info = market.refresh(item, 0, "", adapter=adapter, kinds=("subsets",))
    except market.MarketUnavailable as exc:
        raise PartOutError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - any API failure
        raise PartOutError(f"BrickLink did not give the inventory of {item.item_type} {item.number}: {exc}") from None
    store(item, info["subsets"].data if "subsets" in info else [])
    rows = list(item.contents.select_related("child", "color"))
    if not rows:
        raise PartOutError(f"BrickLink has no inventory for {item.item_type} {item.number}")
    return rows


def store(item: CatalogItem, data) -> int:
    """Keep a BrickLink subsets answer as CatalogInventory rows (alternates and counterparts are kept but marked)."""
    from django.utils import timezone

    from apps.channels.market import BL_TYPE_LETTER

    totals: dict = OrderedDict()
    for group in data or []:
        for entry in group.get("entries", []):
            info = entry.get("item") or {}
            letter = BL_TYPE_LETTER.get(info.get("type", ""), "")
            if not letter or not info.get("no"):
                continue
            color_id = int(entry.get("color_id") or 0) if letter == ItemType.PART else 0
            flags = (bool(entry.get("is_counterpart")), bool(entry.get("is_alternate")))
            for extra, qty in ((False, int(entry.get("quantity") or 0)), (True, int(entry.get("extra_quantity") or 0))):
                if qty:
                    key = (letter, info["no"], color_id, extra) + flags
                    name = totals.get(key, (0, ""))[1] or info.get("name", "")
                    totals[key] = (totals.get(key, (0, ""))[0] + qty, name)
    now = timezone.now()
    item.contents.all().delete()
    colors = set(Color.objects.values_list("pk", flat=True))
    for (letter, number, color_id, extra, counterpart, alternate), (qty, name) in totals.items():
        import html

        child = CatalogItem.objects.get_or_create(item_type=letter, number=number,
                                                  defaults={"name": html.unescape(name)[:300]})[0]
        if color_id not in colors:
            Color.objects.create(id=color_id, name=f"Colour {color_id}")
            colors.add(color_id)
        CatalogInventory.objects.create(parent=item, child=child, color_id=color_id, quantity=qty, is_extra=extra,
                                        is_counterpart=counterpart, is_alternate=alternate, fetched_at=now)
    return len(totals)


SPLITS = [("whole", "Keep minifigs and sub-sets whole"), ("sets", "Keep minifigs whole"),
          ("figs", "Keep sub-sets whole"), ("all", "Take everything apart")]
SPLIT_HINTS = {
    "whole": "Minifigs and small sets packed inside stay complete, to sell as one item. Everything else becomes parts.",
    "sets": "Minifigs stay complete. Small sets packed inside become parts.",
    "figs": "Small sets packed inside stay complete. Minifigs become parts (head, torso, legs, accessories).",
    "all": "Down to the last piece: minifigs and small sets packed inside become parts too.",
}


def parts(sets: dict, *, figs: str = "whole", extras: bool = True, counterparts: bool = False,
          alternates: bool = False, instructions: bool = False, box: bool = False, adapter=None,
          progress=None) -> "OrderedDict":
    """{(item, color_id): quantity} for {set item: number of sets}. figs ('whole', 'sets', 'figs', 'all') says what is
    taken apart further: sub-sets ('sets'), minifigs ('figs'), or both ('all'). Instructions and box are BrickLink's I and O
    items with the set's number."""
    if figs == "parts":
        figs = "figs"
    out: OrderedDict = OrderedDict()

    def deeper(child) -> bool:
        if child.item_type == ItemType.MINIFIG:
            return figs in ("figs", "all")
        return child.item_type == ItemType.SET and figs in ("sets", "all")

    seen: set = set()

    def add(item, times, depth=0):
        rows = inventory(item, adapter=adapter)
        if progress is not None and item.pk not in seen:
            seen.add(item.pk)
            progress(add=1)
        for row in rows:
            if (row.is_counterpart and not counterparts) or (row.is_alternate and not alternates) \
                    or (row.is_extra and not extras):
                continue
            qty = row.quantity * times
            if depth < 3 and deeper(row.child):
                if progress is not None and row.child.pk not in seen:
                    progress(total=progress.total + 1)
                add(row.child, qty, depth + 1)
                continue
            key = (row.child, row.color_id)
            out[key] = out.get(key, 0) + qty

    if progress is not None:
        progress(done=0, total=len(sets), text="Inventories from BrickLink")
    for item, times in sets.items():
        add(item, times)
        if item.item_type != ItemType.SET:
            continue
        for wanted, kind in ((instructions, ItemType.INSTRUCTION), (box, ItemType.ORIGINAL_BOX)):
            if wanted:
                extra = CatalogItem.objects.get_or_create(item_type=kind, number=item.number,
                                                          defaults={"name": item.name or item.number})[0]
                out[(extra, 0)] = out.get((extra, 0), 0) + times
    return out


SECTIONS = [("", "Parts"), ("counterpart", "Counterpart items"), ("extra", "Extra items"),
            ("alternate", "Alternate items")]


SECTION_CHOICES = {  # what a part-out does with each kind (Settings › Inventory › Part-outs, and the Part out page)
    "counterpart": [("section", "List apart, not ticked"), ("skip", "Leave out")],
    "alternate": [("section", "List apart, not ticked"), ("skip", "Leave out")],
    "extra": [("section", "List apart, not ticked"), ("merge", "Add to the parts' quantities"), ("skip", "Leave out")],
}


def section_choices(settings=None, data=None) -> dict:
    """{kind: choice}: from the form `data` (fields counterparts / alternates / extras), else the shop's settings."""
    if settings is None:
        from apps.inventory.models import InventorySettings

        settings = InventorySettings.current()
    out = {}
    for kind, field in (("counterpart", "counterparts"), ("alternate", "alternates"), ("extra", "extras")):
        value = (data or {}).get(field) or getattr(settings, f"part_out_{field}", "section")
        out[kind] = value if value in dict(SECTION_CHOICES[kind]) else "section"
    return out


def sectioned(sets: dict, *, how: dict | None = None, progress=None, adapter=None, **options) -> "OrderedDict":
    """Like parts(), but counterparts, extra pieces and alternates as chosen in `how` ({kind: section / skip /
    merge}, default section): {section: {(item, color): qty}}, section "" for the parts (Yves 5 Dec)."""
    how = {"counterpart": "section", "alternate": "section", "extra": "section", **(how or {})}
    flags = {"extras": how["extra"] == "merge", "counterparts": False, "alternates": False}
    base = parts(sets, progress=progress, adapter=adapter, **{**options, **flags})
    out = OrderedDict([("", base)])
    for section, flag in (("counterpart", "counterparts"), ("extra", "extras"), ("alternate", "alternates")):
        if how[section] != "section":
            continue
        more = parts(sets, adapter=adapter, **{**options, **flags, flag: True})
        diff = OrderedDict((k, q - base.get(k, 0)) for k, q in more.items() if q > base.get(k, 0))
        if diff:
            out[section] = diff
    return out


# --- Selling prices for new parts ----------------------------------------------------------------------------------

PRICE_SOURCES = [
    ("smart", "Smart price (your price formula)"),
    ("sold_avg", "Last 6 months sales average"),
    ("sold_qty", "Last 6 months sales average by quantity"),
    ("stock_avg", "Current items for sale average"),
    ("stock_qty", "Current items for sale average by quantity"),
    ("own", "I will enter my own prices"),
]
FALLBACKS = [("", "Leave it empty, I'll fill it in")] + [s for s in PRICE_SOURCES if s[0] not in ("smart", "own")]
GUIDE_KEYS = {"sold_avg": ("sold", "avg_price"), "sold_qty": ("sold", "qty_avg_price"),
              "stock_avg": ("stock", "avg_price"), "stock_qty": ("stock", "qty_avg_price")}


def _one_price(item, color_id: int, condition: str, source: str, formula, market: str) -> Decimal | None:
    """The price from one source on one market, from cached BrickLink data only."""
    from apps.channels.models import MarketInfo
    from apps.inventory.models import Lot

    if source == "smart":
        from copy import copy

        from apps.inventory import repricing

        level = copy(formula)
        level.market = market
        lot = Lot(item=item, color_id=color_id, condition=condition, price=Decimal(0), price_locked=False)
        guides = repricing.load_guides([lot], {market})
        return repricing.suggest(lot, level, guides, avg_cost=None).price
    if source not in GUIDE_KEYS:
        return None
    kind, field = GUIDE_KEYS[source]
    color = color_id if item.item_type == ItemType.PART else 0
    row = MarketInfo.objects.filter(item=item, color_id=color, condition=condition, kind=kind, market=market).first()
    value = (row.data or {}).get(field) if row else None
    return Decimal(str(value)) if value not in (None, "", 0, "0") else None


def steps(source: str, fallback: str, formula) -> list[tuple[str, str]]:
    """(source, market) in the order they are tried: the chosen source from your price guide market up to
    worldwide (Belgium -> EU -> Europe -> worldwide), then the fallback the same way."""
    from apps.channels.market import ladder

    markets = ladder(formula.market)
    return [(src, m) for src in dict.fromkeys((source, fallback)) if src and src != "own" for m in markets]


def price_for(item, color_id: int, condition: str, source: str, *, fallback: str = "", decimals: int = 2,
              formula=None) -> Decimal | None:
    """A selling price (EUR incl. VAT) for a part you don't stock yet, from BrickLink price guides already fetched.
    None means the shop fills it in (also for 'own')."""
    from apps.inventory.models import PricingFormula

    formula = formula or PricingFormula.current()
    for src, market in steps(source, fallback, formula):
        price = _one_price(item, color_id, condition, src, formula, market)
        if price is not None and price > 0:
            return price.quantize(Decimal(1).scaleb(-decimals))
    return None


def new_lines(purchase: Purchase) -> list[PurchaseLine]:
    """Lines still waiting that would make a new lot (no lot of that part, colour and condition yet)."""
    from apps.inventory.models import Lot

    waiting = list(purchase.lines.filter(stock_batch__isnull=True, included=True).select_related("item"))
    have = set(Lot.objects.filter(item_id__in={l.item_id for l in waiting}, status=Lot.Status.ACTIVE,
                                  for_part_out=False).values_list("item_id", "color_id", "condition"))
    return [l for l in waiting if (l.item_id, l.color_id, l.condition) not in have]


BATCH = 15  # price guides fetched together (2 calls each, run in parallel)


def fetch_prices(purchase: Purchase, *, calls: int = 100, adapter=None, stats: dict | None = None,
                 progress=None) -> tuple[int, int]:
    """Fetch BrickLink price guides for new parts still without a selling price (2 calls per market, going up from
    your market only as far as needed), then price them. Stops at `calls`. Returns (priced, still without a price)."""
    from apps.channels import market as bl
    from apps.inventory.models import PricingFormula

    formula = PricingFormula.current()
    source, fallback = purchase.price_source or "smart", purchase.price_fallback
    if source == "own" and not fallback:
        raise PartOutError("This part-out uses your own prices: fill them in on the lines")
    todo = [l for l in new_lines(purchase) if not l.sell_price]
    plan = steps(source, fallback, formula)
    if progress is not None:
        progress(done=0, total=len(todo), text="Parts priced from BrickLink")
    used = priced = 0
    at = {line.pk: 0 for line in todo}  # the step each line has reached
    pending = list(todo)
    while pending:
        # price what the stored guides allow; a line stops at the first market not fetched yet
        need, still = {}, []
        for line in pending:
            price = None
            while at[line.pk] < len(plan):
                src, market = plan[at[line.pk]]
                if not bl.cached(line.item, line.color_id, line.condition, market).get("sold"):
                    need.setdefault((line.item_id, line.color_id, line.condition, market),
                                    (line.item, line.color_id, line.condition, market))
                    break
                price = _one_price(line.item, line.color_id, line.condition, src, formula, market)
                if price is not None and price > 0:
                    break
                at[line.pk] += 1
            if price is not None and price > 0:
                line.sell_price = price.quantize(Decimal("0.01"))
                line.save(update_fields=["sell_price"])
                priced += 1
            elif at[line.pk] < len(plan):
                still.append(line)
                continue
            if progress is not None:
                progress(add=1)
        pending = still
        if not need:
            break
        # fetch the missing guides together (parallel, a batch at a time so the progress keeps moving)
        batch = list(need.values())[:min(BATCH, (calls - used) // 2)]
        if not batch:
            break
        try:
            bl.refresh_guides(batch, adapter=adapter)
        except bl.MarketUnavailable as exc:
            raise PartOutError(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - budget or network: keep what was priced so far
            raise PartOutError(f"BrickLink stopped answering ({exc}). {priced} parts got a price.") from None
        used += 2 * len(batch)
        if stats is not None:
            stats["calls"] = stats.get("calls", 0) + 2 * len(batch)
    return priced, len(todo) - priced


def auto_fetch(*, calls: int = 300, adapter=None) -> list[str]:
    """Background run (with the outbox, every 5 minutes): fetch BrickLink prices for open part-outs and purchases
    with parted-out lines, up to `calls` API calls. Settings › Inventory › Part-outs can turn it off."""
    from apps.inventory.models import InventorySettings

    if not InventorySettings.current().part_out_auto_prices:
        return []
    out = []
    open_ = Purchase.objects.filter(status__in=[Purchase.Status.DRAFT, Purchase.Status.PARTIAL]).exclude(
        price_source="").exclude(price_source="own", price_fallback="").order_by("id")
    for purchase in open_:
        if calls < 2:
            break
        stats = {}
        try:
            priced, left = fetch_prices(purchase, calls=calls, adapter=adapter, stats=stats)
        except PartOutError as exc:
            out.append(f"#{purchase.number}: {exc}")
            break
        calls -= stats.get("calls", 0)
        if priced or left:
            out.append(f"#{purchase.number}: {priced} priced, {left} without a price")
    return out


def sheet_rows(found: dict, condition: str, *, source: str = "smart", fallback: str = "", decimals: int = 2,
               comments: str = "", section: str = "") -> list[SheetRow]:
    """The parts as sheet rows for the check page (no price paid: the goods total is spread over them). New parts
    get a selling price from `source` (or `fallback`) where BrickLink data was fetched before: no API calls here."""
    from apps.inventory.models import Lot, PricingFormula

    formula = PricingFormula.current()
    items = {i.pk for (i, _c) in found}
    have = set(Lot.objects.filter(item_id__in=items, condition=condition, status=Lot.Status.ACTIVE, for_part_out=False)
               .values_list("item_id", "color_id"))
    rows = []
    ordered = sorted(found.items(), key=lambda kv: (kv[0][0].item_type != ItemType.MINIFIG, -kv[1], kv[0][0].number))
    for n, ((item, color_id), qty) in enumerate(ordered, start=1):
        new = (item.pk, color_id) not in have
        price = price_for(item, color_id, condition, source, fallback=fallback, decimals=decimals,
                          formula=formula) if new else None
        rows.append(SheetRow(line=n, values={
            "type": item.item_type, "number": item.number, "name": item.name or "",
            "color": str(color_id) if item.item_type == ItemType.PART else "", "condition": condition,
            "quantity": str(qty), "price": str(price) if price is not None else "",
            "comments": comments if new else "", "section": section,
        }))
    return rows


# --- Parting out a line of a purchase, in place (like BrickStore) ---------------------------------------------------

def split_line(line: PurchaseLine, *, extras: bool = True, adapter=None) -> int:
    """Replace a waiting minifig / set line by what it contains, in the same receipt, condition and quantity
    (Yves 5 Dec: BrickStore's "Part out item"). Parts already on the receipt are added to. What was paid for the
    line is shared over the parts by their price (else per piece). Returns the number of part lines."""
    if StockBatch.objects.filter(purchase_line=line).exists():
        raise PartOutError("This line is in stock already: part it out from Inventory › Part out")
    if line.item.item_type not in PARTABLE:
        raise PartOutError(f"{line.item.item_type} {line.item.number} has nothing to part out")
    by_section = sectioned({line.item: line.quantity}, how=section_choices(), adapter=adapter)
    found = OrderedDict(((ic, sec), q) for sec, d in by_section.items() for ic, q in d.items())  # ((item, colour), section)
    if not by_section.get(""):
        raise PartOutError(f"BrickLink has no inventory for {line.item.item_type} {line.item.number}")
    purchase = line.purchase
    source, fallback = purchase.price_source or "smart", purchase.price_fallback
    from apps.inventory.models import Lot

    keys = {ic for ic, _sec in found}
    have = set(Lot.objects.filter(item_id__in={i.pk for (i, _c) in keys}, condition=line.condition,
                                  status=Lot.Status.ACTIVE, for_part_out=False).values_list("item_id", "color_id"))
    prices = {ic: price_for(ic[0], ic[1], line.condition, source, fallback=fallback) for ic in keys}
    new_price = {ic: None if (ic[0].pk, ic[1]) in have else prices[ic] for ic in keys}
    paid = {}
    regular = by_section[""]
    if line.price_paid is not None:  # share what the line cost over its parts (counterparts etc. are not included)
        total = line.price_paid * line.quantity
        weight = {k: (prices[k] or Decimal(0)) * q for k, q in regular.items()}
        if not all(weight.values()):
            weight = {k: Decimal(q) for k, q in regular.items()}
        whole = sum(weight.values())
        paid = {k: (total * weight[k] / whole / regular[k]).quantize(Decimal("0.0001")) for k in regular}
    with transaction.atomic():
        for ((item, color_id), section), qty in found.items():
            same = (purchase.lines.filter(receipt_no=line.receipt_no, item=item, color_id=color_id, section=section,
                                          condition=line.condition, stock_batch__isnull=True)
                    .exclude(pk=line.pk).first())
            share = paid.get((item, color_id)) if not section else None
            if same is not None and (same.price_paid is None) == (share is None):
                if share is not None:
                    same.price_paid = ((same.price_paid * same.quantity + share * qty)
                                       / (same.quantity + qty)).quantize(Decimal("0.0001"))
                same.quantity += qty
                same.save(update_fields=["quantity", "price_paid", "updated_at"])
                continue
            PurchaseLine.objects.create(
                purchase=purchase, receipt_no=line.receipt_no, item=item, color_id=color_id,
                condition=line.condition, quantity=qty, price_paid=share,
                sell_price=new_price[(item, color_id)], comments=line.comments,
                included=line.included and not section, section=section,
                note=f"From {line.item.item_type} {line.item.number}"[:300])
        line.delete()
    return len(regular)


def split_quantity(line: PurchaseLine, quantity: int) -> PurchaseLine:
    """Take `quantity` off a waiting line onto a new line just like it (Yves 5 Dec): to part out only some minifigs
    or sets, or to put some pieces in another bin. The new line has no bin yet."""
    if StockBatch.objects.filter(purchase_line=line).exists():
        raise PartOutError("This line is in stock already")
    if not 0 < quantity < line.quantity:
        raise PartOutError(f"Split off between 1 and {line.quantity - 1} of the {line.quantity}")
    with transaction.atomic():
        line.quantity -= quantity
        line.save(update_fields=["quantity", "updated_at"])
        new = PurchaseLine.objects.get(pk=line.pk)
        new.pk = None
        new.id = None
        new.quantity, new.location_code, new.bricqer_batch_item_no = quantity, "", None
        new.expected_quantity = None
        new.save()
    return new


# --- Taking the sets out -------------------------------------------------------------------------------------------

def _post_waiting(line: PurchaseLine, quantity: int, user=None) -> StockBatch:
    """A set still waiting on its purchase goes in stock (as a receipt of its own) so it can leave again."""
    from .posting import post_receipt

    purchase = line.purchase
    if quantity > line.quantity:
        raise PartOutError(f"Purchase #{purchase.number} has {line.quantity} x {line.item.number}, not {quantity}")
    receipt = (purchase.lines.aggregate(n=Max("receipt_no"))["n"] or 0) + 1
    if quantity < line.quantity:  # the rest keeps waiting on its own receipt
        line.quantity -= quantity
        line.save(update_fields=["quantity"])
        line.pk = None
        line.quantity = quantity
    line.receipt_no = receipt
    if line.sell_price is None:
        from apps.inventory.models import Lot

        lot = Lot.objects.filter(item=line.item, color=line.color, condition=line.condition,
                                 completeness=line.completeness).first()
        line.sell_price = lot.price if lot else Decimal("0.01")  # goes straight out again; never sold at this price
    line.save()
    try:
        post_receipt(purchase, receipt, user=user)
    except Exception as exc:  # PostingError and friends: say which purchase blocks it
        raise PartOutError(f"Purchase #{purchase.number}: {exc}") from None
    return StockBatch.objects.get(purchase_line=line)


@transaction.atomic
def start(picks: list[Pick], *, description: str = "", user=None) -> Purchase:
    """Take the picked sets out of stock and open the part-out purchase (no lines yet: the parts come as a receipt).
    Its goods total is what the sets cost (EUR, excl. VAT)."""
    picks = [p for p in picks if p.quantity > 0]
    if not picks:
        raise PartOutError("Tick at least one set to part out")
    number = (Purchase.objects.select_for_update().aggregate(n=Max("number"))["n"] or 0) + 1
    counts: OrderedDict = OrderedDict()
    for p in picks:
        counts[p.item] = counts.get(p.item, 0) + p.quantity
    label = ", ".join(f"{n} x {i.number}" for i, n in counts.items())
    purchase = Purchase.objects.create(
        number=number, description=(description or f"Part-out {label}")[:300], purchase_date=date.today(),
        currency="EUR", status=Purchase.Status.DRAFT, allocation_method=Purchase.AllocationMethod.MANUAL)
    total, unknown = Decimal(0), []
    for p in picks:
        batch = p.batch if p.batch else _post_waiting(p.line, p.quantity, user=user)
        batch = StockBatch.objects.select_for_update().select_related("lot__item").get(pk=batch.pk)
        if p.quantity > batch.quantity_remaining:
            raise PartOutError(f"{batch.lot.item.number}: {p.quantity} wanted, {batch.quantity_remaining} left in stock")
        batch.quantity_remaining -= p.quantity
        batch.save(update_fields=["quantity_remaining", "updated_at"])
        StockMovement.objects.create(lot=batch.lot, batch=batch, kind=StockMovement.Kind.PART_OUT,
                                     quantity=-p.quantity, unit_cost=batch.unit_cost,
                                     reference=f"purchase:{number}", user=user, reason="Parted out")
        PartOutSource.objects.create(purchase=purchase, batch=batch, quantity=p.quantity, unit_cost=batch.unit_cost)
        if batch.unit_cost is None:
            unknown.append(batch.lot.item.number)
        else:
            total += batch.unit_cost * p.quantity
        _queue(batch.lot)
    purchase.invoice_total = None if unknown else total.quantize(Decimal("0.01"))
    purchase.notes = "Sets parted out:\n" + "\n".join(_source_note(s) for s in purchase.part_out_sources.all())
    if unknown:
        purchase.notes += "\nNo cost known for " + ", ".join(unknown) + ": enter the goods total yourself."
    purchase.save(update_fields=["invoice_total", "notes", "updated_at"])
    return purchase


def origin_line(batch: StockBatch):
    """The purchase line a batch came from, also through moves between lots."""
    seen = 0
    while batch is not None and batch.purchase_line_id is None and batch.moved_from_id and seen < 20:
        batch, seen = batch.moved_from, seen + 1
    return batch.purchase_line if batch is not None else None


def _source_note(s: PartOutSource) -> str:
    line = origin_line(s.batch)
    where = f"purchase #{line.purchase.number}" + (f" ({line.purchase.supplier})" if line.purchase.supplier else "") \
        if line else "opening stock"
    cost = f"€{s.unit_cost:.2f}" if s.unit_cost is not None else "no cost"
    return f"{s.quantity} x {s.batch.lot.item.number} from {where} at {cost} each"


def _queue(lot):
    from apps.channels.outbox import queue_lot

    queue_lot(lot)


def is_part_out(purchase: Purchase) -> bool:
    return purchase.part_out_sources.exists()


@transaction.atomic
def undo(purchase: Purchase, user=None) -> int:
    """Put the sets back in stock (before any part is in stock). Returns how many sets went back."""
    if StockBatch.objects.filter(purchase_line__purchase=purchase).exists():
        raise PartOutError("Parts of this part-out are in stock already: the sets can't go back")
    n = 0
    for s in purchase.part_out_sources.select_related("batch__lot"):
        batch = StockBatch.objects.select_for_update().get(pk=s.batch_id)
        batch.quantity_remaining += s.quantity
        batch.save(update_fields=["quantity_remaining", "updated_at"])
        StockMovement.objects.create(lot=batch.lot, batch=batch, kind=StockMovement.Kind.PART_OUT,
                                     quantity=s.quantity, unit_cost=batch.unit_cost,
                                     reference=f"purchase:{purchase.number}", user=user,
                                     reason="Part-out deleted: set back in stock")
        _queue(batch.lot)
        n += s.quantity
    purchase.part_out_sources.all().delete()
    return n


@transaction.atomic
def set_aside(lot, quantity: int, *, to_part_out: bool = True, user=None):
    """Move `quantity` sets from the sale lot to the part-out lot of the same set (or back, to_part_out=False),
    oldest first. Each moved batch keeps its received date and cost. Returns the lot they went to."""
    from apps.inventory.models import Lot

    if lot.for_part_out == to_part_out:
        raise PartOutError("These sets are there already")
    if quantity <= 0:
        raise PartOutError("Say how many sets")
    target = Lot.objects.filter(item=lot.item, color=lot.color, condition=lot.condition,
                                completeness=lot.completeness, status=Lot.Status.ACTIVE,
                                for_part_out=to_part_out).order_by("id").first()
    if target is None:
        target = Lot.objects.create(item=lot.item, color=lot.color, condition=lot.condition,
                                    completeness=lot.completeness, price=lot.price if not to_part_out else Decimal(0),
                                    managed_by=Lot.ManagedBy.OWN, is_listed=not to_part_out,
                                    for_part_out=to_part_out)
    batches = list(StockBatch.objects.select_for_update().filter(lot=lot, quantity_remaining__gt=0)
                   .order_by("received_at", "id"))
    if sum(b.quantity_remaining for b in batches) < quantity:
        raise PartOutError(f"Only {sum(b.quantity_remaining for b in batches)} in this lot")
    left = quantity
    why = "Put aside to part out" if to_part_out else "Back for sale from the part-out stock"
    for b in batches:
        if not left:
            break
        take = min(left, b.quantity_remaining)
        origin = (StockBatch.objects.select_for_update().filter(pk=b.moved_from_id, lot=target).first()
                  if b.moved_from_id else None)
        if origin is not None:  # going back where they came from: the original batch gets them back, no new batch
            b.quantity_remaining -= take
            b.quantity_received -= take
            b.save(update_fields=["quantity_remaining", "quantity_received", "updated_at"])
            origin.quantity_remaining += take
            origin.save(update_fields=["quantity_remaining", "updated_at"])
            new = origin
        else:
            b.quantity_remaining -= take
            b.save(update_fields=["quantity_remaining", "updated_at"])
            new = StockBatch.objects.create(lot=target, received_at=b.received_at, quantity_received=take,
                                            quantity_remaining=take, unit_cost=b.unit_cost, moved_from=b)
        StockMovement.objects.create(lot=lot, batch=b, kind=StockMovement.Kind.PART_OUT, quantity=-take,
                                     unit_cost=b.unit_cost, reference=f"lot:{target.pk}", user=user, reason=why)
        StockMovement.objects.create(lot=target, batch=new, kind=StockMovement.Kind.PART_OUT, quantity=take,
                                     unit_cost=b.unit_cost, reference=f"lot:{lot.pk}", user=user, reason=why)
        left -= take
    _queue(lot)
    _queue(target)
    return target
