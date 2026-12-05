"""BrickLink market data for the lot page: price guide (last 6 months sold, now for sale), where an item
appears (sets, minifigs) and what a set contains. Fetched on demand and cached, so opening a lot costs no
API calls; a refresh costs 4 calls of the daily 5,000.
"""

import html
from collections import OrderedDict
from datetime import timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone

from apps.catalog.models import CatalogItem, ItemType

from .adapters.bricklink import TYPE_TO_BL
from .models import Channel, MarketInfo, MarketSale, MarketSnapshot

MAX_AGE = timedelta(days=7)
# BrickLink price guide filters: a region, or an ISO country code. It filters on where the seller is.
MARKETS = [("", "Worldwide"), ("europe", "Europe"), ("eu", "European Union"), ("BE", "Belgium"),
           ("NL", "Netherlands"), ("DE", "Germany"), ("FR", "France")]
REGIONS = {"europe", "eu"}
KINDS = ("sold", "stock", "supersets", "subsets")


def ladder(market: str) -> list[str]:
    """The market and the wider ones above it: Belgium -> European Union -> Europe -> worldwide."""
    if market == "":
        return [""]
    if market == "europe":
        return ["europe", ""]
    if market == "eu":
        return ["eu", "europe", ""]
    from apps.core.models import Country

    country = Country.objects.filter(code=market).first()
    in_eu = country.is_eu if country else market in dict(MARKETS)
    return [market] + (["eu"] if in_eu else []) + ["europe", ""]


class MarketUnavailable(Exception):
    pass


def _key(item: CatalogItem, color_id: int, condition: str, kind: str, market: str = "") -> dict:
    is_guide = kind in ("sold", "stock")
    color = color_id if item.item_type == ItemType.PART else 0
    return {"item": item, "color_id": color, "condition": condition if is_guide else "", "kind": kind,
            "market": market if is_guide else ""}


def cached(item: CatalogItem, color_id: int, condition: str, market: str = "") -> dict:
    out = {}
    for kind in KINDS:
        row = MarketInfo.objects.filter(**_key(item, color_id, condition, kind, market)).first()
        if row:
            out[kind] = row
    return out


def is_stale(rows: dict) -> bool:
    return len(rows) < len(KINDS) or any(timezone.now() - r.fetched_at > MAX_AGE for r in rows.values())


def refresh(item: CatalogItem, color_id: int, condition: str, adapter=None, market: str = "",
            kinds=KINDS) -> dict:
    """Fetch the BrickLink answers (all four, or only `kinds`) and store them.

    Raises MarketUnavailable without a BrickLink channel."""
    if adapter is None:
        from .adapters import adapter_for

        channel = Channel.objects.filter(kind=Channel.Kind.BRICKLINK).first()
        if channel is None:
            raise MarketUnavailable("No BrickLink channel set up")
        adapter = adapter_for(channel)
    bl_type = TYPE_TO_BL[item.item_type]
    path = f"/items/{bl_type}/{item.number}"
    color = color_id if item.item_type == ItemType.PART else 0
    guide = {"new_or_used": condition, "currency_code": "EUR", "color_id": color}
    if market in REGIONS:
        guide["region"] = market
    elif market:
        guide["country_code"] = market
    calls = {
        "sold": lambda: adapter._call("GET", path + "/price", {**guide, "guide_type": "sold"}, label="price_guide"),
        "stock": lambda: adapter._call("GET", path + "/price", {**guide, "guide_type": "stock"},
                                       label="price_guide"),
        "supersets": lambda: adapter._call("GET", path + "/supersets", {"color_id": color} if color else None,
                                           label="supersets"),
        "subsets": lambda: (adapter._call("GET", path + "/subsets", label="subsets")
                            if item.item_type in (ItemType.SET, ItemType.MINIFIG, ItemType.GEAR) else []),
    }
    answers = {kind: calls[kind]() for kind in KINDS if kind in kinds}
    _store(item, color_id, condition, market, answers)
    return cached(item, color_id, condition, market)


def _store(item, color_id: int, condition: str, market: str, answers: dict):
    now = timezone.now()
    for kind, data in answers.items():
        MarketInfo.objects.update_or_create(**_key(item, color_id, condition, kind, market),
                                            defaults={"data": data or {}, "fetched_at": now})
        if kind in ("sold", "stock"):
            record_history(item, color_id, condition, kind, market, data or {}, now)


def _guide_params(item: CatalogItem, color_id: int, condition: str, market: str, kind: str) -> tuple:
    color = color_id if item.item_type == ItemType.PART else 0
    params = {"new_or_used": condition, "currency_code": "EUR", "color_id": color, "guide_type": kind}
    if market in REGIONS:
        params["region"] = market
    elif market:
        params["country_code"] = market
    return f"/items/{TYPE_TO_BL[item.item_type]}/{item.number}/price", params, "price_guide"


def refresh_guides(entries: list[tuple], adapter=None, kinds=("sold", "stock")):
    """Fetch price guides for many (item, color_id, condition, market) at once and store them. With the real
    BrickLink adapter the calls run in parallel (much faster than one by one); same API call count."""
    if not entries:
        return
    if adapter is None:
        from .adapters import adapter_for

        channel = Channel.objects.filter(kind=Channel.Kind.BRICKLINK).first()
        if channel is None:
            raise MarketUnavailable("No BrickLink channel set up")
        adapter = adapter_for(channel)
    calls = [_guide_params(item, c, cond, m, kind) for (item, c, cond, m) in entries for kind in kinds]
    if hasattr(adapter, "_call_many"):
        data = adapter._call_many(calls)
    else:  # adapters without parallel support: one by one
        data = [adapter._call("GET", path, params, label=label) for path, params, label in calls]
    it = iter(data)
    for item, c, cond, m in entries:
        _store(item, c, cond, m, {kind: next(it) for kind in kinds})


def _when(value):
    from django.utils.dateparse import parse_datetime

    if not value:
        return None
    when = parse_datetime(str(value).replace("Z", "+00:00"))
    if when is not None and timezone.is_naive(when):
        when = when.replace(tzinfo=dt_timezone.utc)
    return when


def record_history(item: CatalogItem, color_id: int, condition: str, kind: str, market: str, data: dict, now=None):
    """Keep what a price guide fetch showed: a snapshot of its figures for today, and for "sold" every sale.

    Sales are merged: those from the oldest sale in this answer onwards are replaced by the answer (BrickLink
    shows all of them), older ones are kept, so the history grows beyond BrickLink's 6 months."""
    from django.db import transaction

    now = now or timezone.now()
    key = _key(item, color_id, condition, kind, market)
    base = {"item": item, "color_id": key["color_id"], "condition": condition, "market": market}
    with transaction.atomic():
        MarketSnapshot.objects.update_or_create(
            **base, kind=kind, day=timezone.localdate(now),
            defaults={"lots": int(data.get("unit_quantity") or 0), "quantity": int(data.get("total_quantity") or 0),
                      "min_price": _d(data.get("min_price")), "avg_price": _d(data.get("avg_price")),
                      "qty_avg_price": _d(data.get("qty_avg_price")), "max_price": _d(data.get("max_price"))})
        if kind != "sold":
            return
        sales = []
        for r in data.get("price_detail") or []:
            when, price = _when(r.get("date_ordered")), _d(r.get("unit_price"))
            if when is None or price is None:
                continue
            sales.append(MarketSale(**base, ordered_at=when, quantity=int(r.get("quantity") or 0), unit_price=price,
                                    seller_country=(r.get("seller_country_code") or "")[:2],
                                    buyer_country=(r.get("buyer_country_code") or "")[:2]))
        if not sales:
            return
        start = min(s.ordered_at for s in sales)
        MarketSale.objects.filter(**base, ordered_at__gte=start).delete()
        MarketSale.objects.bulk_create(sales, batch_size=2000)


def stored_monthly_sales(item: CatalogItem, color_id: int, condition: str, market: str, since: str) -> list[dict]:
    """Like monthly_sales, from the kept history (which can go back further than BrickLink's 6 months)."""
    color = color_id if item.item_type == ItemType.PART else 0
    rows = (MarketSale.objects.filter(item=item, color_id=color, condition=condition, market=market)
            .order_by("ordered_at").values("ordered_at", "quantity", "unit_price"))
    return monthly_sales({"price_detail": [{"date_ordered": r["ordered_at"].strftime("%Y-%m-%dT%H:%M:%S"),
                                            "quantity": r["quantity"], "unit_price": r["unit_price"]} for r in rows]},
                         since)


def _d(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except Exception:
        return None


def guide_summary(data: dict) -> dict | None:
    if not data:
        return None
    return {"lots": data.get("unit_quantity") or 0, "qty": data.get("total_quantity") or 0,
            "min": _d(data.get("min_price")), "max": _d(data.get("max_price")),
            "avg": _d(data.get("avg_price")), "qty_avg": _d(data.get("qty_avg_price"))}


def monthly_sales(data: dict, since: str = "") -> list[dict]:
    """Sold price guide detail -> per month: pieces sold and their average price (quantity-weighted).

    since ('2026-06'): BrickLink sometimes lists a few much older sales; they are left out of the chart."""
    months: OrderedDict = OrderedDict()
    rows = sorted((data or {}).get("price_detail") or [], key=lambda r: r.get("date_ordered") or "")
    for r in rows:
        month = (r.get("date_ordered") or "")[:7]
        price = _d(r.get("unit_price"))
        if not month or price is None or month < since:
            continue
        m = months.setdefault(month, {"month": month, "qty": 0, "value": Decimal(0)})
        m["qty"] += int(r.get("quantity") or 0)
        m["value"] += price * int(r.get("quantity") or 0)
    out = []
    for m in months.values():
        m["avg"] = (m["value"] / m["qty"]).quantize(Decimal("0.01")) if m["qty"] else None
        out.append(m)
    return out


def appears_in(data) -> dict:
    """Supersets answer -> {'sets': n, 'minifigs': n, 'other': n}."""
    counts = {"sets": 0, "minifigs": 0, "other": 0}
    for group in data or []:
        for entry in group.get("entries", []):
            t = (entry.get("item") or {}).get("type")
            counts["sets" if t == "SET" else "minifigs" if t == "MINIFIG" else "other"] += 1
    return counts


def contains(data) -> dict:
    """Subsets answer -> {'lots': n, 'pieces': n} in the item's inventory (counterparts and alternates left out)."""
    lots = pieces = 0
    for group in data or []:
        for entry in group.get("entries", []):
            if not entry.get("is_counterpart") and not entry.get("is_alternate"):
                lots += 1
                pieces += int(entry.get("quantity") or 0)
    return {"lots": lots, "pieces": pieces}


def _six_months_before(when) -> str:
    return _months_before(when, 6)


def _months_before(when, n: int) -> str:
    """The first month of the last n months, counting the month of `when` ('2026-07' for 6 months to Dec)."""
    year, month = when.year, when.month - (n - 1)
    while month <= 0:
        year, month = year - 1, month + 12
    return f"{year:04d}-{month:02d}"


def _history_from(item: CatalogItem, color_id: int, condition: str, market: str):
    color = color_id if item.item_type == ItemType.PART else 0
    first = (MarketSale.objects.filter(item=item, color_id=color, condition=condition, market=market)
             .order_by("ordered_at").values_list("ordered_at", flat=True).first())
    return first.date() if first else None


def panel(item: CatalogItem, color_id: int, condition: str, price: Decimal, market: str = "") -> dict:
    """Everything the lot page's market panel shows, from the cache."""
    rows = cached(item, color_id, condition, market)
    sold = rows.get("sold")
    stock = rows.get("stock")
    sold_sum = guide_summary(sold.data) if sold else None
    sell_through = None
    if sold_sum and stock and stock.data.get("total_quantity"):
        sell_through = round(100 * sold_sum["qty"] / (sold_sum["qty"] + stock.data["total_quantity"]))
    sup = appears_in(rows["supersets"].data) if "supersets" in rows else None
    months = []
    if sold:
        months = stored_monthly_sales(item, color_id, condition, market, _months_before(sold.fetched_at, 12))
        if not months:
            months = monthly_sales(sold.data, _six_months_before(sold.fetched_at))
    top_qty = max((m["qty"] for m in months), default=0)
    top_price = max([m["avg"] for m in months if m["avg"] is not None] + [price], default=price)
    for m in months:
        m["qty_pct"] = round(100 * m["qty"] / top_qty) if top_qty else 0
        m["avg_pct"] = round(100 * m["avg"] / top_price) if m["avg"] and top_price else 0
    return {
        "has_data": "sold" in rows, "stale": is_stale(rows), "market": market,
        "market_label": dict(MARKETS).get(market, market),
        "fetched_at": min((r.fetched_at for r in rows.values()), default=None),
        "sold": sold_sum, "stock": guide_summary(stock.data) if stock else None,
        "sell_through": sell_through, "appears": sup,
        "contains": contains(rows["subsets"].data) if "subsets" in rows else None,
        "months": months, "history_from": _history_from(item, color_id, condition, market), "price_pct": round(100 * price / top_price) if top_price else 0,
    }


BL_TYPE_LETTER = {"SET": "S", "PART": "P", "MINIFIG": "M", "GEAR": "G", "BOOK": "B", "INSTRUCTION": "I",
                  "ORIGINAL_BOX": "O", "CATALOG": "C"}


def _entry(entry: dict, color_id: int = 0) -> dict:
    item = entry.get("item") or {}
    letter = BL_TYPE_LETTER.get(item.get("type", ""), "")
    color = color_id if letter == "P" else 0
    img = {"S": "SN", "P": "PN", "M": "MN", "G": "GN", "B": "BN", "I": "IN", "O": "ON"}.get(letter)
    return {"type": letter, "no": item.get("no", ""), "name": html.unescape(item.get("name", "")), "color_id": color,
            "quantity": int(entry.get("quantity") or 0),
            "image": f"https://img.bricklink.com/ItemImage/{img}/{color}/{item.get('no', '')}.png" if img else "",
            "url": f"https://www.bricklink.com/v2/catalog/catalogitem.page?{letter or 'P'}={item.get('no', '')}"
                   + (f"#T=C&C={color}" if letter == "P" else "")}


def superset_list(data, kind: str) -> list[dict]:
    """Supersets answer -> the sets ('S') or minifigs ('M') an item appears in, for the lot page tabs."""
    out = []
    for group in data or []:
        for entry in group.get("entries", []):
            row = _entry(entry)
            if (row["type"] == kind) or (kind == "other" and row["type"] not in ("S", "M")):
                out.append(row)
    return sorted(out, key=lambda r: r["no"])


def subset_list(data) -> list[dict]:
    """Subsets answer -> what the item contains (counterparts and alternates left out), biggest quantities first."""
    out = []
    for group in data or []:
        for entry in group.get("entries", []):
            if not entry.get("is_counterpart") and not entry.get("is_alternate"):
                out.append(_entry(entry, int(entry.get("color_id") or 0)))
    return sorted(out, key=lambda r: (-r["quantity"], r["no"]))
