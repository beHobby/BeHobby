"""The nightly marketplace check (shadow_compare) explained for shop owners: per kind of difference what it
means and what to do, the rows with item names and colours, and a CSV download. No admin pages needed."""

import csv
import io

from django.urls import reverse

from apps.catalog.models import CatalogItem, Color

KINDS = {  # summary key: (title, what it means, what to do)
    "quantity_differences": (
        "Quantity differs",
        "The lot is on the marketplace and in BeSync, but the marketplace shows another quantity than BeSync "
        "can sell (stock minus units reserved for open orders and the safety stock).",
        "Once BeSync manages this marketplace, the next sync corrects the quantity. While Bricqer still "
        "manages it, a few differences are normal: orders and stock changes reach both tools at different times."),
    "reserved_differences": (
        "Open order not taken off",
        "The marketplace shows exactly the units of an order that is still open in BeSync. BeSync takes those "
        "units off; the marketplace (Bricqer while it is the master) does not. So one of the two sees that order "
        "differently: it may be shipped or cancelled already, or Bricqer does not know it.",
        "Open the order: if it is shipped or cancelled on the marketplace, update it in BeSync. If it is really "
        "open, the marketplace sells units you no longer have: check the quantity in Bricqer."),
    "price_differences": (
        "Price differs",
        "The marketplace price is not the BeSync price (the lot price plus this marketplace's % in Settings).",
        "Check the lot price in BeSync. Once BeSync manages this marketplace, the next sync sends the BeSync price."),
    "only_on_platform": (
        "Only on the marketplace",
        "A lot is for sale on the marketplace, but BeSync finds no lot in stock with the same item, colour "
        "and condition. A buyer can order something BeSync does not know.",
        "Look for the item in your bins: add it to stock in BeSync, or remove it from the marketplace."),
    "only_in_our_stock": (
        "Only in BeSync",
        "The lot is in stock and set to be listed in BeSync, but it is not for sale on the marketplace. "
        "You may miss sales.",
        "Once BeSync manages this marketplace, it lists these lots. Until then, check them in Bricqer."),
    "unmapped_items": (
        "Item not known",
        "The marketplace does not say which BrickLink item this is (BrickOwl lists some new sets and sticker "
        "sheets without a BrickLink number), so BeSync cannot link it to a lot.",
        "Usually nothing: BeSync links these by quantity and price when it can. Check the item on the marketplace "
        "if it stays here."),
    "ambiguous": (
        "Several lots fit",
        "More than one of your lots has the same item, colour and condition, and BeSync cannot tell which one "
        "this marketplace lot is.",
        "Merge the lots in BeSync, or give them different conditions or prices."),
}




def _split_item(code: str) -> tuple[str, str]:
    return (code[:1], code[1:]) if code and code[:1] != "?" else ("", code.lstrip("?"))


def rows(job, kinds=None) -> dict[str, list[dict]]:
    """{kind: [row, ...]} for a shadow_compare job run, in KINDS order, with names and colours looked up."""
    examples = (job.summary or {}).get("examples", {})
    picked = [k for k in KINDS if (kinds is None or k in kinds)]
    raw = {k: examples.get(k) or [] for k in picked}
    codes = {_split_item(r.get("item", "")) for rs in raw.values() for r in rs}
    names = {}
    for t in {t for t, _ in codes if t}:
        for number, name in CatalogItem.objects.filter(
                item_type=t, number__in=[n for tt, n in codes if tt == t]).values_list("number", "name"):
            names[(t, number)] = name
    colours = dict(Color.objects.values_list("id", "name"))
    out = {}
    for kind, rs in raw.items():
        out[kind] = []
        for r in rs:
            t, number = _split_item(r.get("item", ""))
            cond = {"N": "New", "U": "Used"}.get(r.get("condition"), r.get("condition") or "")
            if r.get("completeness") and r["completeness"] not in ("C", ""):
                cond += {"B": " (incomplete)", "S": " (sealed)"}.get(r["completeness"], "")
            colour_id = r.get("color_id")
            out[kind].append({
                "item": f"{t}{number}" if t else number, "name": names.get((t, number), ""),
                "colour": colours.get(colour_id, "") if colour_id else "",
                "condition": cond, "external_id": r.get("external_id", ""),
                "remote_quantity": r.get("remote_quantity"), "remote_price": _price(r.get("remote_price")),
                "our_quantity": r.get("our_quantity"), "our_price": _price(r.get("our_price")),
                "lot_id": r.get("lot_id"),
                "orders": [(n, ch, reverse("sales:order", args=[pk])) for pk, n, ch in r.get("orders") or []],
                "lot_url": reverse("inventory:lot", args=[r["lot_id"]]) if r.get("lot_id") else "",
            })
    return out


def _price(value) -> str:
    if value in (None, ""):
        return ""
    return f"{float(value):.2f}"


def latest_jobs():
    """The last finished check of each marketplace that is not paused."""
    from apps.core.models import JobRun

    from .models import Channel
    from .status import HIDDEN_KINDS

    out = []
    for ch in Channel.objects.exclude(kind__in=HIDDEN_KINDS).exclude(mode=Channel.Mode.PAUSED).order_by("name"):
        job = (JobRun.objects.filter(name=f"shadow_compare:{ch.name}", status=JobRun.Status.OK)
               .order_by("-started_at").first())
        if job:
            out.append(job)
    return out


def as_csv(job, kinds=None, base_url="") -> str:
    return as_csv_many([job], kinds, base_url)


def as_csv_many(jobs, kinds=None, base_url="") -> str:
    """Semicolon CSV (opens straight in Excel with Belgian settings), with a BOM for the accents. Every line
    names the marketplace, and says "not in BeSync" / "not on <marketplace>" instead of leaving cells empty."""
    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Marketplace", "Difference", "Item", "Name", "Colour", "Condition", "Marketplace lot ID",
                "Quantity on the marketplace", "Price on the marketplace", "Quantity in BeSync", "Price in BeSync",
                "BeSync lot", "What to do", "Checked", "Open orders"])
    for job in jobs:
        _write_job(w, job, kinds, base_url)
    return buf.getvalue()


def _write_job(w, job, kinds, base_url):
    channel = job.name.split(":", 1)[1]
    from django.utils import timezone

    checked = f"{timezone.localtime(job.started_at):%d/%m/%Y %H:%M}"
    for kind, rs in rows(job, kinds).items():
        title, _, todo = KINDS[kind]
        for r in rs:
            if kind == "only_in_our_stock":
                theirs = [f"not on {channel}"] * 3
            else:
                theirs = [r["external_id"], _n(r["remote_quantity"]), _eu(r["remote_price"])]
            if kind in ("only_on_platform", "unmapped_items"):
                ours = ["not in BeSync"] * 3
            else:
                ours = [_n(r["our_quantity"]), _eu(r["our_price"]), base_url + r["lot_url"] if r["lot_url"] else ""]
            orders = ", ".join(f"{n} ({ch})" for n, ch, _ in r["orders"])
            w.writerow([channel, title, r["item"], r["name"], r["colour"], r["condition"], *theirs, *ours, todo,
                        checked, orders])


def _eu(price: str) -> str:
    return price.replace(".", ",")


def _n(v):
    return "" if v is None else v
