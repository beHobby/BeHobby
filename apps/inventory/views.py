"""Inventory menu: browse lots, open one to change price, location or quantity, and add stock from BrickStore."""

import json
from datetime import date
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, JsonResponse
from django.views.decorators.http import require_POST
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from apps.bricqer.importer import _split_locations
from apps.catalog.models import Category, Color, ItemType
from apps.core import progress, vat
from apps.core.vat import excl_vat
from apps.purchasing.brickstore import BrickStoreError, add_receipt, draft_purchase_from_bsx, parse_bsx
from apps.channels import market
from apps.core.models import AiUsage
from apps.purchasing import invoice_reader, landed, marketplace_orders, part_out, table_import
from apps.purchasing.invoice_reader import InvoiceError
from apps.purchasing.marketplace_orders import OrderImportError
from apps.purchasing.table_import import SheetError
from apps.purchasing.models import Completeness, Purchase, PurchaseCost, PurchaseLine, Supplier
from apps.purchasing.costs import CostError, correct_batch_cost, respread_purchase
from apps.purchasing.posting import PostingError, allocate_by_price, post_receipt, publish_receipt, stockroom_lots
from apps.sales.picker import settings_for
from apps.sales.picking import image_url

from . import backup, browse, brickognize, columns, export, history, phone, photos, restore, rules
from .models import (CostAdjustment, InventorySettings, Lot, LotLocation, LotPhoto, PricingFormula, StockBatch,
                     StockMovement)
from .services import InsufficientStock, set_batch_quantity, set_locations, update_lot

PER_PAGE = 50


def _money(text) -> Decimal | None:
    text = (text or "").strip().replace("€", "").replace(",", ".")
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"{text!r} is not an amount") from None
    if value < 0:
        raise ValueError("Amounts can't be negative")
    return value


OPEN = (Purchase.Status.DRAFT, Purchase.Status.PARTIAL)


def _drafts() -> int:
    return Purchase.objects.filter(status__in=OPEN).count()


def _whole(text, what) -> int:
    try:
        value = int(str(text or "").strip())
    except ValueError:
        raise ValueError(f"{what}: enter a whole number") from None
    if value < 0:
        raise ValueError(f"{what} can't be negative")
    return value


def _percent(text) -> Decimal:
    value = _money(text) or Decimal(0)
    if value > 100:
        raise ValueError("Sale can't be more than 100%")
    return value


def _market_for(request) -> str:
    """The one BrickLink market: Settings › Price formula (the shop's). The lot page can show another one for a
    look (?market=), without changing the setting."""
    choice = request.POST.get("market") if request.method == "POST" else request.GET.get("market")
    if choice is not None and choice in dict(market.MARKETS):
        return choice
    return PricingFormula.current().market


def _queue(lot):
    from apps.channels.outbox import queue_lot

    queue_lot(lot)


@staff_member_required
def inventory(request):
    f = browse.Filters.from_request(request.GET)
    qs = browse.lots(f)
    page = Paginator(qs, PER_PAGE).get_page(request.GET.get("page"))
    rows = list(page.object_list)
    locs = {}
    for ll in LotLocation.objects.filter(lot__in=rows).select_related("location").order_by("-is_primary", "location__code"):
        locs.setdefault(ll.lot_id, []).append(ll.location.code)
    own = photos.main_thumbs([lot.pk for lot in rows])  # own main picture wins over the catalogue one
    for lot in rows:
        lot.image = own.get(lot.pk) or image_url(lot.item, lot.color_id)
        lot.codes = locs.get(lot.pk, [])
        lot.avg_cost = lot.cost_value / lot.qty if lot.qty and lot.cost_value is not None else None
        lot.markup = None if lot.for_part_out else markup_on_cost(lot.price, lot.avg_cost)
    prefs = settings_for(request.user)
    shown = columns.for_user(prefs)
    heads = _sort_heads(f, _without(request.GET, "page", "sort", "dir"))
    browse.page_extras(rows, {columns.NEEDS[c.key] for c in shown if c.key in columns.NEEDS})
    params = request.GET.copy()
    params.pop("page", None)
    by_type = browse.type_counts(f)
    colors = browse.color_counts(f)
    rest = _without(request.GET, "page", "type")
    tabs = [("", "All", sum(by_type.values()), not f.type, rest)] + [
        (v, TYPE_TABS.get(v, label + "s"), by_type.get(v, 0), v in f.type,
         rest + "".join(f"type={t}&" for t in browse.toggle_type(f.type, v)))
        for v, label in ItemType.choices if by_type.get(v) or v in f.type]
    return render(request, "inventory/list.html", {
        "f": f, "page": page, "rows": rows, "totals": browse.totals(qs), "tabs": tabs,
        "types": ItemType.choices, "stocks": browse.STOCK_FILTERS, "sorts": browse.SORTS,
        "query": params.urlencode(), "drafts": _drafts(),
        "base_query": _without(request.GET, "page", "type"),
        "head_cells": [(c, heads.get(c.sort)) for c in shown],
        "colors": colors, "categories": browse.category_counts(f),
        "purchases": browse.purchase_choices(f), "scan_kinds": brickognize.KINDS,
        "columns": shown, "chooser": columns.chooser(shown), "next": request.get_full_path(),
        "export_formats": export.FORMATS, "floor_pct": PricingFormula.current().min_markup_pct, "export_query": _without(request.GET, "page", "format"),
        "color_name": _picked_name(colors, "color_id", "color__name", f.color) if f.color is not None else "",
        "category_name": (Category.objects.filter(pk=f.category).values_list("name", flat=True).first() or "")
        if f.category else "",
        "chips": _filter_chips(request.GET, f, colors),
    })


TYPE_TABS = {"G": "Gear", "O": "Original boxes", "C": "Catalogs"}


def _filter_chips(get, f, colors) -> list[tuple[str, str]]:
    """The filters in use (item types aside, the tabs show those), each with the link that takes it off."""
    chips = []

    def add(label, *names):
        chips.append((label, _without(get, "page", *names)))

    if f.q:
        add(f"“{f.q}”", "q")
    if f.condition:
        add("New" if f.condition == "N" else "Used", "condition")
    if f.stock != "in":
        add(dict(browse.STOCK_FILTERS)[f.stock], "stock")
    if f.listed:
        add({"listed": "Listed for sale", "stockroom": "Stockroom", "partout": "Part-out stock"}[f.listed], "listed")
    if f.managed:
        add("Still in Bricqer" if f.managed == "bricqer" else "BeSync lots", "managed")
    if f.location:
        add(f"Location {f.location}…", "location")
    if f.color is not None:
        add(_picked_name(colors, "color_id", "color__name", f.color) or f"Colour {f.color}", "color")
    if f.category:
        add(Category.objects.filter(pk=f.category).values_list("name", flat=True).first() or "Category", "category")
    if f.qty_active:
        parts = [f"≥ {f.qmin}" if f.qmin is not None else "", f"≤ {f.qmax}" if f.qmax is not None else "",
                 {"yes": "bulk", "no": "no bulk"}.get(f.bulk, ""), "low stock" if f.low else ""]
        add("Quantity " + " · ".join(p for p in parts if p), "qmin", "qmax", "bulk", "low")
    if f.price_active:
        parts = [f"≥ €{f.pmin}" if f.pmin is not None else "", f"≤ €{f.pmax}" if f.pmax is not None else "",
                 {"yes": "on sale", "no": "not on sale"}.get(f.sale, ""),
                 {"yes": "locked", "no": "not locked"}.get(f.locked, ""), "below floor" if f.floor else ""]
        add("Price " + " · ".join(p for p in parts if p), "pmin", "pmax", "sale", "locked", "floor")
    if f.smart_active:
        parts = [{"higher": "higher", "lower": "lower", "same": "same", "none": "none"}.get(f.smart, ""),
                 f"sell-through ≥ {f.str_min}%" if f.str_min is not None else "",
                 f"sell-through ≤ {f.str_max}%" if f.str_max is not None else ""]
        add("Smart price " + " · ".join(p for p in parts if p), "smart", "smart_pct", "str_min", "str_max")
    if f.purchase:
        add(f"Purchase #{f.purchase}", "purchase")
    if f.note_active:
        add(f"Notes “{f.note}”" if f.note else ("With notes" if f.has_note == "yes" else "Without notes"),
            "note", "has_note")
    return chips


def _sort_heads(f, query: str) -> dict:
    """Each column header's link: the first click sorts the usual way, clicking the sorted column again flips it."""
    heads = {}
    for key, _ in browse.SORTS:
        usual_desc = key in browse.DESC_FIRST
        on = f.sort == key
        desc = (not f.desc) if on else usual_desc
        href = f"?{query}sort={key}" + (("&dir=desc" if desc else "&dir=asc") if desc != usual_desc else "")
        heads[key] = {"href": href, "on": on, "arrow": ("↓" if f.desc else "↑") if on else ""}
    return heads


def _picked_name(rows, key, name, value) -> str:
    return next((r[name] for r in rows if r[key] == value), "") or (
        Color.objects.filter(pk=value).values_list("name", flat=True).first() or "")


@staff_member_required
@require_POST
def save_columns(request):
    """Customize the view: the ticked columns in the order they were put in (or back to the default)."""
    prefs = settings_for(request.user)
    purchase = request.POST.get("kind") == "purchase"
    chosen = [] if request.POST.get("action") == "reset" else columns.clean(request.POST.getlist("col"),
                                                                             purchase=purchase)
    setattr(prefs, "purchase_columns" if purchase else "inventory_columns", chosen)
    prefs.save()
    back = request.POST.get("next", "")
    return redirect(back if back.startswith("/inventory/") else reverse("inventory:list"))


@staff_member_required
def export_lots(request):
    """Inventory › Export: the lots matching the list's filters (every page) in the chosen format."""
    from django.http import HttpResponse

    fmt = request.GET.get("format", "excel")
    if fmt not in {f[0] for f in export.FORMATS}:
        fmt = "excel"
    f = browse.Filters.from_request(request.GET)
    content, media, ext = export.render(fmt, browse.lots(f))
    name = f"besync-inventory-{timezone.localtime():%Y-%m-%d}" + (f"-{f.type}" if f.type else "")
    response = HttpResponse(content, content_type=media)
    response["Content-Disposition"] = f'attachment; filename="{name}.{ext}"'
    return response


@staff_member_required
def backups(request):
    """Inventory › Backups: make a backup by hand (with a note why), download or delete one."""
    if request.method == "POST":
        if request.POST.get("action") == "make":
            path = backup.make(note=request.POST.get("note", ""), user=request.user.get_username())
            messages.success(request, f"Backup made: {path.name}.")
        elif request.POST.get("action") == "delete" and backup.delete(request.POST.get("name", "")):
            messages.success(request, "Backup deleted.")
        elif request.POST.get("action") == "upload" and request.FILES.get("file"):
            try:
                path = backup.upload(request.FILES["file"])
                messages.success(request, f"Backup added: {path.name}.")
            except ValueError as e:
                messages.error(request, str(e))
        return redirect("inventory:backups")
    return render(request, "inventory/backups.html", {"backups": backup.backups(), "drafts": _drafts()})


@staff_member_required
def backup_restore(request, name):
    """Restore from one backup: pick what to put back, see what would change, then do it."""
    from django.http import Http404

    chosen = backup.backups_by_name().get(name)
    if chosen is None:
        raise Http404("No such backup")
    keys = [k for k, _, _ in restore.PARTS]
    source = request.POST if request.method == "POST" else request.GET
    parts = [k for k in source.getlist("part") if k in keys] if "parts" in source else list(restore.DEFAULT_PARTS)
    if request.method == "POST":
        try:
            done, safety = restore.run(name, parts, user=request.user)
        except restore.RestoreError as e:
            messages.error(request, str(e))
            return redirect("inventory:backups")
        messages.success(request, f"Restored {done.lots} lots from the backup of "
                                  f"{timezone.localtime(chosen.made):%d/%m/%Y %H:%M}. The inventory as it was just "
                                  f"before is saved as a backup too, so you can go back.")
        return redirect("inventory:backups")
    try:
        p = restore.plan(chosen.path, parts)
    except restore.RestoreError as e:
        messages.error(request, str(e))
        return redirect("inventory:backups")
    return render(request, "inventory/restore.html", {
        "b": chosen, "plan": p, "parts": [(k, label, help, k in parts) for k, label, help in restore.PARTS],
        "sample": p.sample(), "drafts": _drafts(),
    })


@staff_member_required
def backup_download(request, name):
    from django.http import FileResponse, Http404

    path = backup.path_for(name)
    if path is None:
        raise Http404("No such backup")
    return FileResponse(open(path, "rb"), as_attachment=True, filename=path.name, content_type="application/zip")


@staff_member_required
@require_POST
def phone_link(request):
    """Photo search › Phone camera: the user's pairing link (QR code, short code) for their phone."""
    link = phone.link_for(request.user)
    url = request.build_absolute_uri(reverse("inventory:phone", args=[link.token]))
    return JsonResponse({"token": link.token, "code": link.code, "url": url, "qr": phone.qr_svg(url),
                         "short_url": request.build_absolute_uri(reverse("inventory:phone_code")),
                         "poll": reverse("inventory:phone_results", args=[link.token])})


@staff_member_required
def phone_results(request, token):
    """The computer asks for the phone's new photo searches (after the last one it showed)."""
    link = phone.live(token=token)
    if link is None or link.user_id != request.user.pk:
        return JsonResponse({"error": "This phone link has expired. Choose the phone camera again."}, status=404)
    after = browse._int(request.GET.get("after")) or 0
    return JsonResponse({"phone_seen": link.phone_seen_at.isoformat() if link.phone_seen_at else None,
                         "last": link.photos, "results": [r for r in link.results if r["seq"] > after]})


def phone_code(request):
    """On the phone: type the short code shown on the computer (no login needed)."""
    error = ""
    if request.method == "POST":
        link = phone.live(code=request.POST.get("code", ""))
        if link:
            return redirect("inventory:phone", link.token)
        error = "That code is unknown or has expired. Check the code on the computer."
    return render(request, "inventory/phone_code.html", {"error": error})


def phone_camera(request, token):
    """The phone's camera page. The token in the address is the key, so the phone needs no login."""
    link = phone.live(token=token)
    if link is None:
        return render(request, "inventory/phone_code.html",
                      {"error": "This link has expired. Choose “Phone camera” on the computer again."}, status=404)
    if request.method == "POST":
        if link.photos >= link.MAX_PHOTOS:
            return JsonResponse({"error": "This link has reached its photo limit. Pair the phone again."}, status=429)
        photo = request.FILES.get("photo")
        try:
            answer = brickognize.predict(photo, request.POST.get("kind", ""))
        except brickognize.ScanError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        result = brickognize.matches(answer)
        phone.add_result(link, phone.thumbnail(photo), result)
        return JsonResponse(result)
    if link.phone_seen_at is None:
        link.phone_seen_at = timezone.now()
        link.save(update_fields=["phone_seen_at"])
    return render(request, "inventory/phone_camera.html", {"link": link, "kinds": brickognize.KINDS})


@staff_member_required
@require_POST
def scan(request):
    """Photo search: forward the photo to Brickognize and say what we have of each match."""
    try:
        answer = brickognize.predict(request.FILES.get("photo"), request.POST.get("kind", ""))
    except brickognize.ScanError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(brickognize.matches(answer))


def markup_on_cost(price, cost) -> Decimal | None:
    """Profit excl. VAT as a % of the cost: price 114.54 incl. 21% VAT (94.66 excl.), cost 81.66 -> 15.9%."""
    if cost is None or not cost:
        return None
    return (excl_vat(price) - cost) / cost * 100


def _without(get, *names) -> str:
    """The current filters as a query string, minus some parameters (for the type tabs and column sorting)."""
    params = get.copy()
    for name in names:
        params.pop(name, None)
    text = params.urlencode()
    return text + "&" if text else ""


@staff_member_required
def lot_detail(request, pk):
    lot = get_object_or_404(Lot.objects.select_related("item", "color"), pk=pk)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "save":
                fields = {
                    "comments": request.POST.get("comments", "").strip()[:500],
                    "remarks": request.POST.get("remarks", "").strip()[:500],
                    "is_listed": request.POST.get("is_listed") == "1" and not lot.for_part_out,
                    "price_locked": request.POST.get("price_locked") == "1",
                    "min_price": _money(request.POST.get("min_price")),
                    "bulk": max(_whole(request.POST.get("bulk"), "Bulk"), 1),
                    "reorder_point": (_whole(request.POST.get("reorder_point"), "Low stock")
                                      if request.POST.get("reorder_point", "").strip() else None),
                    "sale_percent": _percent(request.POST.get("sale_percent")),
                }
                if lot.item.item_type == ItemType.SET and request.POST.get("completeness") in Completeness.values:
                    fields["completeness"] = request.POST["completeness"]
                changed = update_lot(lot, price=_money(request.POST.get("price")) or lot.price, user=request.user,
                                     **fields)
                ean = request.POST.get("ean", "").strip()[:20]
                if "ean" in request.POST and ean != lot.item.ean:
                    history.log(lot, "ean", lot.item.ean, ean, request.user)
                    lot.item.ean = ean
                    lot.item.save(update_fields=["ean", "updated_at"])
                    changed.append("ean")
                if changed:
                    _queue(lot)
                messages.success(request, "Saved." if changed else "Nothing changed.")
            elif action == "move":
                old = list(LotLocation.objects.filter(lot=lot).order_by("-is_primary", "location__code")
                           .values_list("location__code", flat=True))
                inv = InventorySettings.current()
                new = rules.codes(request.POST.get("new_location", ""), inv)
                if not new:
                    raise ValueError("Enter the new location")
                if inv.location_strategy == InventorySettings.LocationStrategy.ONE:
                    wanted = new[:1]  # Settings › Inventory: one bin per lot
                else:
                    wanted = old + [c for c in new if c not in old] if request.POST.get("mode") == "add" else new
                set_locations(lot, wanted, user=request.user)
                messages.success(request, f"Location: {', '.join(old) or 'none'} → {', '.join(wanted)}.")
            elif action == "batches":
                typed = request.POST.get("reason", "").strip()
                if not typed and any(
                        (request.POST.get(f"c{b.pk}") or "").strip()
                        and _money(request.POST[f"c{b.pk}"]) != b.unit_cost for b in lot.batches.all()):
                    messages.warning(request, "A cost change needs a reason: say why (wrong invoice, shipping added…).",
                                     extra_tags="field:reason")
                    return redirect(reverse("inventory:lot", args=[lot.pk]) + "#stock")
                reason = typed[:300] or "Batch quantity corrected"
                total = 0
                for batch in lot.batches.all():
                    raw = request.POST.get(f"b{batch.pk}")
                    if raw is None or raw.strip() == "":
                        continue
                    total += set_batch_quantity(batch, _whole(raw, "Quantity"), user=request.user, reason=reason)
                costs = 0
                for batch in lot.batches.all():
                    raw = request.POST.get(f"c{batch.pk}")
                    if raw is not None and raw.strip() and _money(raw) != batch.unit_cost:
                        costs += correct_batch_cost(batch, _money(raw), user=request.user,
                                                    reason=request.POST.get("reason", "").strip())
                if total:
                    _queue(lot)
                done = ([f"quantity {total:+d}, now {lot.quantity}"] if total else []) + (
                    [f"{costs} cost{'s' if costs != 1 else ''} corrected"] if costs else [])
                messages.success(request, ("Batches updated: " + ", ".join(done) + ".") if done else "Nothing changed.")
            elif action in ("aside", "back"):
                try:
                    target = part_out.set_aside(lot, _whole(request.POST.get("quantity"), "Quantity"),
                                                to_part_out=action == "aside", user=request.user)
                except part_out.PartOutError as exc:
                    raise ValueError(str(exc)) from None
                messages.success(request, ("Put aside to part out: " if action == "aside" else "Back for sale: ")
                                 + f"{request.POST.get('quantity')} in lot {target.pk}.")
                return redirect("inventory:lot", pk=target.pk if action == "back" else lot.pk)
            elif action == "photo_add":
                files = request.FILES.getlist("photos")
                if not files:
                    raise ValueError("Choose one or more pictures first.")
                added = 0
                for f in files:
                    try:
                        photos.add(lot, f, user=request.user)
                        added += 1
                    except photos.PhotoError as exc:
                        messages.warning(request, str(exc))
                if added:
                    history.log(lot, "picture", "", f"{added} added", request.user)
                    messages.success(request, f"{added} picture{'s' if added != 1 else ''} added.")
            elif action == "photo_catalogue":
                photos.make_main(None, lot)
                history.log(lot, "picture", "own main picture", "catalogue picture is main", request.user)
                messages.success(request, "The catalogue picture is the main picture again.")
            elif action.startswith("photo_main:") or action.startswith("photo_delete:"):
                photo = get_object_or_404(LotPhoto, pk=action.split(":", 1)[1], lot=lot)
                if action.startswith("photo_main:"):
                    photos.make_main(photo)
                    history.log(lot, "picture", "", f"picture {photo.pk} is main", request.user)
                    messages.success(request, "This picture now replaces the catalogue picture.")
                else:
                    history.log(lot, "picture", f"picture {photo.pk}", "deleted", request.user)
                    photos.delete(photo)
                    messages.success(request, "Picture deleted.")
            elif action == "photo_channels":
                from apps.channels import photos as channel_photos

                ids = {c.pk for c in channel_photos.channels()}
                lot.photo_channels = sorted(int(v) for v in request.POST.getlist("send") if v.isdigit() and int(v) in ids)
                lot.photo_done = sorted(int(v) for v in request.POST.getlist("done") if v.isdigit() and int(v) in ids)
                lot.save(update_fields=["photo_channels", "photo_done", "updated_at"])
                messages.success(request, "Saved.")
            elif action == "set_market":  # a look at another market: nothing is saved
                choice = request.POST.get("market", "")
                if choice in dict(market.MARKETS):
                    if not market.cached(lot.item, lot.color_id, lot.condition, choice).get("sold"):
                        try:
                            market.refresh(lot.item, lot.color_id, lot.condition, market=choice)
                        except Exception as exc:  # see "market" below
                            messages.warning(request, f"Couldn't reach BrickLink: {exc}")
                    return redirect(reverse("inventory:lot", args=[lot.pk]) + f"?market={choice}#price-guide")
            elif action == "market":
                try:
                    market.refresh(lot.item, lot.color_id, lot.condition, market=_market_for(request))
                    _store_smart(lot)
                    messages.success(request, "BrickLink price guide updated.")
                except Exception as exc:  # no channel, no credentials, budget, BrickLink down: say so, change nothing
                    messages.warning(request, f"Couldn't reach BrickLink: {exc}")
        except ValueError as exc:
            messages.warning(request, str(exc) if "invalid literal" not in str(exc) else "Enter a whole number.")
        except (InsufficientStock, CostError) as exc:
            messages.warning(request, str(exc))
        tab = request.POST.get("tab", "")
        look = _market_for(request)
        return redirect(reverse("inventory:lot", args=[lot.pk])
                        + (f"?market={look}" if look != PricingFormula.current().market else "")
                        + (f"#{tab}" if tab in LOT_TABS else ""))

    from apps.sales.picker import OPEN
    from apps.sales.models import OrderLine

    batches = list(lot.batches.select_related("purchase_line__purchase__supplier").order_by("received_at", "id"))
    quantity = sum(b.quantity_remaining for b in batches)
    costed = [b for b in batches if b.quantity_remaining and b.unit_cost is not None]
    cost_value = sum((b.quantity_remaining * b.unit_cost for b in costed), Decimal(0))
    costed_units = sum(b.quantity_remaining for b in costed)
    avg_cost = cost_value / costed_units if costed_units else None
    ordered = (OrderLine.objects.filter(lot=lot, order__status__in=OPEN, costs__isnull=True)
               .aggregate(n=Sum(F("quantity") - F("picked_quantity")))["n"] or 0)
    reserved_by = list(OrderLine.objects.filter(lot=lot, order__status__in=OPEN, costs__isnull=True)
                       .select_related("order__channel").order_by("order__ordered_at"))
    location_list = list(LotLocation.objects.filter(lot=lot).order_by("-is_primary", "location__code")
                         .values_list("location__code", flat=True))
    inv = InventorySettings.current()
    return render(request, "inventory/lot.html", {
        "lot": lot, "image": _lot_image(lot), "batches": batches, "quantity": quantity,
        "photos": list(lot.photos.defer("image", "thumb")), "photo_targets": _photo_targets(lot),
        "catalogue_image": image_url(lot.item, lot.color_id),
        "avg_cost": avg_cost, "cost_value": cost_value, "ordered": ordered, "reserved_by": reserved_by, "sell_value": quantity * lot.price,
        "low_rule": rules.rule_for(lot.item.item_type, lot.guide_str, rules.low_stock_rules(inv)),
        "drafts": _drafts(), "one_bin": inv.location_strategy == "one", "upper_bins": inv.uppercase_locations,
        "net_price": excl_vat(lot.price), "vat_factor": vat.factor(),
        "markup": markup_on_cost(lot.price, avg_cost),
        "profit": excl_vat(lot.price) - avg_cost if avg_cost is not None else None,
        "stock_profit": excl_vat(quantity * lot.price) - cost_value if avg_cost is not None else None,
        "location_list": location_list,
        **_history(lot, request.GET),
        "listings": lot.listings.select_related("channel").order_by("channel__name"),
        "market": market.panel(lot.item, lot.color_id, lot.condition, lot.price, _market_for(request)),
        "smart": _smart_price(lot),
        "cost_floor": ((avg_cost * vat.factor()).quantize(Decimal("0.01"), rounding="ROUND_CEILING")
                       if avg_cost else None),
        **_related(lot),
        "markets": market.MARKETS,
        "platforms": _platforms(lot), "links": catalog_links(lot.item, lot.color_id),
        "category_chain": lot.item.category.chain() if lot.item.category_id else [],
        "completeness_choices": [c for c in Completeness.choices if c[0]],
    })


LOT_TABS = ("stock", "pictures", "price-guide", "sets", "minifigs", "contains", "marketplaces", "history")


def _history(lot, get) -> dict:
    f = history.filters(get)
    rows, cut = history.events(lot, f)
    total = (lot.movements.count() + CostAdjustment.objects.filter(batch__lot=lot).count()
             + lot.price_history.count() + lot.changes.count())
    return {"hist": rows, "hist_cut": cut, "hist_f": f, "hist_types": history.TYPES, "hist_total": total}


def _lot_image(lot) -> str:
    """The lot's own main picture when it has one, else the catalogue picture."""
    return photos.thumb_url(lot.main_photo) if lot.main_photo_id else image_url(lot.item, lot.color_id)


def _photo_targets(lot) -> list[dict]:
    from apps.channels import photos as channel_photos

    return channel_photos.targets(lot)


@staff_member_required
def photo(request, pk, size):
    """A lot picture for BeSync screens: thumb, full, or the BrickLink size (800 x 600) to upload there by hand."""
    p = get_object_or_404(LotPhoto, pk=pk)
    if size == "thumb":
        data = bytes(p.thumb)
    elif size == "full":
        data = bytes(p.image)
    elif size == "bricklink":
        data = photos.for_bricklink(p)
    else:
        raise Http404
    resp = HttpResponse(data, content_type="image/jpeg")
    resp["Cache-Control"] = "private, max-age=86400"
    if request.GET.get("download"):
        resp["Content-Disposition"] = f'attachment; filename="{p.lot.item.number}-{p.lot_id}-{p.pk}.jpg"'
    return resp


def photo_public(request, token):
    """The link marketplaces download a picture from (WooCommerce, later eBay...). No login: the long random
    token is the key, and it changes with every new picture."""
    p = get_object_or_404(LotPhoto.objects.only("image"), token=token)
    resp = HttpResponse(bytes(p.image), content_type="image/jpeg")
    resp["Cache-Control"] = "public, max-age=604800"
    return resp


def _related(lot) -> dict:
    """The lot page's Sets / Minifigs / Contains tabs, from the cached BrickLink answers, marking what we have."""
    rows = market.cached(lot.item, lot.color_id, lot.condition)
    sup = rows["supersets"].data if "supersets" in rows else None
    out = {"related_loaded": sup is not None,
           "in_sets": market.superset_list(sup, "S"), "in_minifigs": market.superset_list(sup, "M"),
           "contains_list": market.subset_list(rows["subsets"].data) if "subsets" in rows else []}
    listed = out["in_sets"] + out["in_minifigs"] + out["contains_list"]
    if listed:
        have, qty = {}, {}
        for item_type, number, color_id, lot_pk, units in (
                Lot.objects.filter(item__number__in={r["no"] for r in listed}, batches__quantity_remaining__gt=0)
                .values_list("item__item_type", "item__number", "color_id", "pk")
                .annotate(units=Sum("batches__quantity_remaining")).order_by("-units")):
            key = (item_type, number, color_id if item_type == ItemType.PART else 0)
            have.setdefault(key, lot_pk)  # the lot with the most pieces, new and used added up below
            qty[key] = qty.get(key, 0) + (units or 0)
        colors = {c.pk: c for c in Color.objects.filter(pk__in={r["color_id"] for r in listed if r["color_id"]})}
        for r in listed:
            key = (r["type"], r["no"], r["color_id"])
            r["lot"], r["in_stock"] = have.get(key), qty.get(key, 0)
            r["color"] = colors.get(r["color_id"]) if r["type"] == ItemType.PART else None
    return out


def _platforms(lot):
    """One row per marketplace: the listing id there and whether it is for sale now."""
    from apps.channels.models import Channel

    listings = {l.channel_id: l for l in lot.listings.all()}
    rows = []
    for channel in Channel.objects.filter(kind__in=["bricklink", "brickowl", "woocommerce"]).order_by("name"):
        listing = listings.get(channel.pk)
        if lot.for_part_out:
            status, tone = "Part-out stock", ""
        elif not lot.is_listed:
            status, tone = "Stockroom", "warn"
        elif listing is None or not listing.external_id:
            status, tone = "Not listed", ""
        elif listing.pushed_quantity == 0:
            status, tone = "Sold out", "warn"
        else:
            status, tone = "Active", "ok"
        rows.append({"channel": channel, "listing": listing, "status": status, "tone": tone})
    return rows


BL_TYPE = {"S": "S", "P": "P", "M": "M", "G": "G", "B": "B", "I": "I", "O": "O", "C": "C"}


def catalog_links(item, color_id) -> list[tuple[str, str, str]]:
    """(short label, title, url) for the item on the catalogue sites."""
    from urllib.parse import quote

    number = quote(item.number)
    bl = f"https://www.bricklink.com/v2/catalog/catalogitem.page?{BL_TYPE.get(item.item_type, 'P')}={number}"
    if item.item_type == ItemType.PART and color_id:
        bl += f"#T=S&C={color_id}"
    links = [("BL", "BrickLink catalogue", bl),
             ("BO", "Search on BrickOwl", f"https://www.brickowl.com/search/catalog?query={number}")]
    if item.item_type == ItemType.SET:
        links.append(("RB", "Rebrickable", f"https://rebrickable.com/sets/{number}/"))
        links.append(("BS", "Brickset", f"https://brickset.com/sets/{number}"))
    elif item.item_type == ItemType.PART:
        links.append(("RB", "Rebrickable", f"https://rebrickable.com/parts/{number}/"))
    return links


class AddStockForm(forms.Form):
    file = forms.FileField(label="BrickStore file (.bsx)", required=False)
    supplier = forms.CharField(max_length=200, required=False)
    supplier_order_no = forms.CharField(max_length=100, required=False)
    invoice_no = forms.CharField(max_length=100, required=False)
    purchase_date = forms.DateField(required=False, initial=date.today, widget=forms.DateInput(attrs={"type": "date"}))
    description = forms.CharField(max_length=300, required=False)
    invoice_total = forms.DecimalField(required=False, max_digits=14, decimal_places=2, min_value=0)


@staff_member_required
def add_stock(request):
    form = AddStockForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        data, upload = form.cleaned_data, form.cleaned_data["file"]
        if request.FILES.get("invoice"):
            upload = request.FILES["invoice"]
            try:
                invoice = invoice_reader.read(upload.name, upload.read(), user=request.user)
                if not invoice_reader.sheet_rows(invoice):
                    raise InvoiceError("No product lines found on this invoice")
            except InvoiceError as exc:
                form.add_error(None, str(exc))
                return render(request, "inventory/add.html", _add_context(form))
            purchase = draft_purchase_from_bsx([], description=data["description"] or "")
            return _receive_invoice(request, purchase, new=True, invoice=invoice, file_name=upload.name)
        if request.POST.get("order_ref", "").strip():
            try:
                order, seller = marketplace_orders.fetch(request.POST.get("order_kind", ""), request.POST["order_ref"])
            except OrderImportError as exc:
                form.add_error(None, str(exc))
                return render(request, "inventory/add.html", _add_context(form))
            purchase = draft_purchase_from_bsx([], description=data["description"] or "", invoice_no=data["invoice_no"] or "")
            return _receive_order(request, purchase, new=True, fetched=(order, seller))
        try:
            sheet = _sheet_rows(request, required=False)
            rows = parse_bsx(upload.read()) if upload and sheet is None else []
            purchase = draft_purchase_from_bsx(
                rows, supplier_name=data["supplier"] or "", purchase_date=data["purchase_date"],
                description=data["description"] or (upload.name if upload else ""),
                invoice_total=data["invoice_total"], supplier_order_no=data["supplier_order_no"] or "",
                invoice_no=data["invoice_no"] or "",
            )
        except (BrickStoreError, SheetError) as exc:
            form.add_error("file", str(exc))
        else:
            if sheet is not None:
                return _receive_sheet(request, purchase, sheet)
            if rows:
                units = sum(r.quantity for r in rows)
                messages.success(request, f"Purchase #{purchase.number}: receipt 1 with {len(rows)} lines, {units:,} "
                                          "pieces. Check it, then put it in stock.")
            else:
                messages.success(request, f"Purchase #{purchase.number} started. Add a receipt when the parts arrive.")
            return redirect("inventory:purchase", pk=purchase.pk)
    return render(request, "inventory/add.html", _add_context(form))


def _add_context(form):
    return {
        "form": form, "suppliers": Supplier.objects.values_list("name", flat=True), "drafts": _drafts(),
        "draft_list": Purchase.objects.filter(status__in=OPEN).annotate(
            n=Count("lines"), units=Sum("lines__quantity")).order_by("-number"),
        "order_kinds": list(marketplace_orders.LABELS.items()),
    }


def _sheet_rows(request, required=True):
    """Rows from an Excel / CSV upload or pasted text, or None for a BrickStore file (or nothing, when optional)."""
    upload, paste = request.FILES.get("file"), request.POST.get("paste", "")
    if upload is not None and not upload.name.lower().endswith((".bsx", ".xml")):
        return table_import.rows_from_table(table_import.read_table(upload.name, upload.read()))
    if upload is None and paste.strip():
        return table_import.rows_from_table(table_import.read_text(paste))
    if upload is None and required:
        raise ValueError("Choose a file, or paste rows from a sheet")
    return None


def _fixed_rows(request):
    """The rows sent back from the check page, with the person's fixes (remembered for next time)."""
    data = request.POST
    try:
        raw = json.loads(data.get("rows", "[]"))
    except ValueError:
        raise ValueError("The rows got lost: import the sheet again") from None
    rows = []
    for i, (line, values) in enumerate(raw):
        if data.get(f"skip{i}") == "1":
            continue
        row = table_import.SheetRow(line=line, values={k: str(v) for k, v in values.items()})
        fix = data.get(f"item{i}", "").strip()
        if fix:
            parts = fix.split(None, 1)
            t, number = (parts[0].upper(), parts[1]) if len(parts) == 2 and len(parts[0]) == 1 else ("", fix)
            item = table_import.find_item(t, number)
            if item is None:
                row.values["number"] = fix
            else:
                table_import.remember(row, item=item)
                row.values.update(type=item.item_type, number=item.number)
        fix = data.get(f"color{i}", "").strip()
        if fix:
            color = table_import.find_color(fix)
            if color is None:
                row.values["color"] = fix
            else:
                table_import.remember(row, color=color)
                row.values["color"] = str(color.pk)
        rows.append(row)
    if not rows:
        raise ValueError("Every row was skipped: nothing added")
    return rows


ADD_LINE_TYPES = [("P", "Part"), ("M", "Minifig"), ("S", "Set"), ("G", "Gear"), ("B", "Book"),
                  ("I", "Instructions"), ("O", "Original box"), ("C", "Catalog")]


def _add_line(purchase, data, prefix: str, receipt_no: int | None) -> int:
    """One line typed by hand (item, colour, condition, qty, paid, price), into a receipt or a new one."""
    from apps.purchasing.brickstore import BsxRow

    get = lambda k: (data.get(f"{prefix}_{k}") or "").strip()  # noqa: E731
    number = get("number")
    if not number:
        raise ValueError("Type the item number of the new line")
    item_type = get("type") if get("type") in dict(ADD_LINE_TYPES) else "P"
    item = table_import.find_item(item_type, number)
    if item is None:
        raise ValueError(f"{dict(ADD_LINE_TYPES)[item_type]} {number} is not in the BrickLink catalogue")
    color = None
    if item.item_type == ItemType.PART:
        color = table_import.find_color(get("color"))
        if color is None:
            raise ValueError(f"Colour \"{get('color')}\" is unknown: use the BrickLink colour name" if get("color")
                             else f"Choose the colour of {item.label}")
    qty = _whole(get("qty") or "1", "Quantity")
    if qty < 1:
        raise ValueError("Quantity must be at least 1")
    row = BsxRow(item_type=item.item_type, number=item.number, name=item.name, color_id=color.pk if color else 0,
                 color_name=color.name if color else "", quantity=qty, price=_money(get("price")),
                 cost=_money(get("paid")), condition="N" if get("cond") == "N" else "U", completeness="",
                 location=get("location"), comments="")
    return add_receipt(purchase, [row], receipt_no=receipt_no)


def _receive_sheet(request, purchase, rows):
    """Matched rows become a new receipt; with a problem left, the check page shows every row first."""
    condition = request.POST.get("default_condition", "U") if request.POST.get("default_condition") in ("N", "U") else "U"
    table_import.match(rows, condition)
    bad = [r for r in rows if r.problems]
    if bad:
        return render(request, "inventory/sheet_check.html", {
            "purchase": purchase, "rows": rows, "bad": len(bad), "default_condition": condition,
            "rows_json": json.dumps([[r.line, r.values] for r in rows]), "drafts": _drafts(),
            "colors": Color.objects.exclude(pk=0).order_by("name").values_list("name", flat=True),
        })
    no = add_receipt(purchase, [r.row for r in rows])
    landed.apply_auto(purchase, user=request.user)
    units = sum(r.row.quantity for r in rows)
    messages.success(request, f"Receipt {no} added from the sheet: {len(rows)} lines, {units:,} pieces. "
                              "Nothing is in stock yet.")
    return redirect(f"{reverse('inventory:purchase', args=[purchase.pk])}#r{no}")


def _receive_order(request, purchase, *, new: bool, fetched=None):
    """An order you bought on BrickLink / Brick Owl becomes a receipt (with its shipping and charges)."""
    kind = request.POST.get("order_kind", "")
    order, seller = fetched or marketplace_orders.fetch(kind, request.POST.get("order_ref", ""))
    if not order.lines:
        raise OrderImportError(f"{marketplace_orders.order_label(kind, order.ref)} has no items")
    marketplace_orders.prepare(purchase, kind, order.ref, order, seller, new=new)
    return _receive_sheet(request, purchase, marketplace_orders.sheet_rows(order))


def _receive_invoice(request, purchase, *, new: bool, invoice=None, file_name=""):
    """A supplier invoice (PDF or photo) read with Claude becomes a receipt, checked line by line."""
    if invoice is None:
        upload = request.FILES.get("invoice")
        if upload is None:
            raise ValueError("Choose the invoice (PDF or photo)")
        file_name = upload.name
        invoice = invoice_reader.read(upload.name, upload.read(), user=request.user)
    rows = invoice_reader.sheet_rows(invoice)
    if not rows:
        raise InvoiceError("No product lines found on this invoice")
    invoice_reader.prepare(purchase, invoice, new=new, file_name=file_name)
    if invoice.get("_usage_id"):
        AiUsage.objects.filter(pk=invoice["_usage_id"], purchase=None).update(purchase=purchase)
    return _receive_sheet(request, purchase, rows)


@staff_member_required
def purchase_template(request):
    response = HttpResponse(table_import.template_xlsx(),
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = 'attachment; filename="besync-purchase-lines.xlsx"'
    return response


PURCHASE_TABS = [("draft", "Open"), ("posted", "In stock"), ("imported", "From Bricqer"), ("all", "All")]


@staff_member_required
def purchases(request):
    tab = request.GET.get("tab") if request.GET.get("tab") in dict(PURCHASE_TABS) else "draft"
    q = request.GET.get("q", "").strip()
    qs = Purchase.objects.select_related("supplier").annotate(n=Count("lines"), units=Sum("lines__quantity"))
    if tab == "draft":
        qs = qs.filter(status__in=OPEN)
    elif tab != "all":
        qs = qs.filter(status=tab)
    if q:
        cond = Q(description__icontains=q) | Q(supplier__name__icontains=q)
        if q.lstrip("#").isdigit():
            cond |= Q(number=int(q.lstrip("#"))) | Q(bricqer_purchase_no=int(q.lstrip("#")))
        qs = qs.filter(cond)
    counts = dict(Purchase.objects.values_list("status").annotate(n=Count("id")))
    counts["draft"] = counts.get("draft", 0) + counts.pop("partial", 0)
    page = Paginator(qs.order_by("-number"), PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "inventory/purchases.html", {
        "page": page, "tab": tab, "tabs": [(k, label, counts.get(k) if k != "all" else sum(counts.values()))
                                            for k, label in PURCHASE_TABS], "q": q, "drafts": counts.get("draft", 0)})


def _line_rows(purchase):
    """The purchase lines, each with the lot it goes into: its batch's lot once posted, else the lot posting
    would add it to (same item, colour, condition, completeness), or None for a new lot."""
    order = {k: i for i, (k, _l) in enumerate(part_out.SECTIONS)}
    lines = sorted(purchase.lines.select_related("item", "color", "stock_batch__lot"),
                   key=lambda l: (l.receipt_no, order.get(l.section, 0), l.pk))
    keys = {(l.item_id, l.color_id, l.condition, l.completeness) for l in lines}
    existing = {}
    if keys and purchase.is_open:
        candidates = (Lot.objects.filter(item_id__in={k[0] for k in keys}, status=Lot.Status.ACTIVE)
                      .annotate(qty=Sum("batches__quantity_remaining"),
                                has_bins=Exists(LotLocation.objects.filter(lot=OuterRef("pk")))).order_by("id"))
        for lot in candidates:
            existing.setdefault((lot.item_id, lot.color_id, lot.condition, lot.completeness), lot)
    for line in lines:
        line.image = image_url(line.item, line.color_id)
        batch = getattr(line, "stock_batch", None)
        line.has_batch = batch is not None
        line.lot = batch.lot if batch else existing.get((line.item_id, line.color_id, line.condition, line.completeness))
        line.suggest = []
    lot_ids = {l.lot.pk for l in lines if l.lot is not None and not l.has_batch}
    bins = {}
    for lot_id, code in (LotLocation.objects.filter(lot_id__in=lot_ids).order_by("location__sort_order", "location__code")
                         .values_list("lot_id", "location__code")):
        bins.setdefault(lot_id, []).append(code)
    for line in lines:  # where the pieces go when the field stays empty: the lot's own bins
        line.bins = bins.get(line.lot.pk, []) if line.lot is not None and not line.has_batch else []
        line.stock_tip = _stock_tip(line)
    if purchase.is_open and InventorySettings.current().suggest_old_location:
        for line in lines:  # Settings › Inventory: stock coming back goes to its old bin
            if not line.has_batch and not line.location_code and (line.lot is None or not getattr(line.lot, "has_bins", True)):
                line.suggest = rules.old_bins(line.item_id, line.color_id, line.condition, line.completeness,
                                              line.lot)
    return lines


def _lot_figures(lines, keys: set) -> None:
    """For the optional purchase columns: the lot's pieces in stock now, and price/cost figures per line."""
    if "have" in keys:
        ids = {l.lot.pk for l in lines if l.lot is not None}
        have = dict(StockBatch.objects.filter(lot_id__in=ids).values("lot_id").annotate(q=Sum("quantity_remaining"))
                    .values_list("lot_id", "q"))
        for line in lines:
            line.have = have.get(line.lot.pk, 0) if line.lot is not None else None
    for line in lines:
        price = line.sell_price if line.sell_price is not None else (line.lot.price if line.lot is not None else None)
        cost = (line.stock_batch.unit_cost if line.has_batch else getattr(getattr(line, "plan", None), "cost", None))
        line.value = price * line.quantity if price is not None else None
        line.profit = (excl_vat(price) - cost) if price is not None and cost is not None else None
        line.markup = (line.profit / cost * 100) if line.profit is not None and cost else None


def _section_kinds():
    """(form field, label, choices) for counterparts, alternates and extra pieces on the Part out page / Settings."""
    return [("counterparts", "Counterpart items", "counterpart", part_out.SECTION_CHOICES["counterpart"]),
            ("alternates", "Alternate items", "alternate", part_out.SECTION_CHOICES["alternate"]),
            ("extras", "Extra pieces (the spares LEGO adds)", "extra", part_out.SECTION_CHOICES["extra"])]


def _price_progress(purchase) -> tuple[int, int]:
    """(new lots with a price, new lots) of the lines waiting: the background fetch's progress."""
    lines = [l for l in part_out.new_lines(purchase) if not l.for_part_out]
    return sum(1 for l in lines if l.sell_price is not None), len(lines)


def _stock_tip(line) -> str:
    """Hover text: what you have in stock of this item, colour and condition before these pieces come in."""
    if line.has_batch:
        return ""
    if line.lot is None:
        return "Not in stock yet: these pieces start a new lot"
    qty = line.lot.qty or 0
    tip = f"In stock: {qty:,} piece{'s' if qty != 1 else ''} in lot {line.lot.pk} at €{(line.lot.price or 0):.2f} incl. VAT"
    if line.bins:
        tip += f", bin {', '.join(line.bins)}"
    return tip + f". After this receipt: {qty + line.quantity:,}."


def _receipts(purchase, lines):
    """The lines grouped per receipt (delivery), each with whether it is in stock and what waits in the stockroom."""
    out = {}
    for line in lines:
        r = out.setdefault(line.receipt_no, {"no": line.receipt_no, "lines": [], "units": 0, "waiting": 0,
                                             "received_at": None})
        r["lines"].append(line)
        if line.included:
            r["units"] += line.quantity
            if line.has_batch:
                at = line.stock_batch.received_at
                r["received_at"] = min(r["received_at"] or at, at)
            else:
                r["waiting"] += 1
    for r in out.values():
        r["in_stock"] = r["received_at"] is not None and not r["waiting"]
        r["stockroom"] = stockroom_lots(purchase, r["no"]).count() if r["received_at"] else 0
        r["figs"] = sum(1 for l in r["lines"] if not l.has_batch and l.item.item_type == "M")
    return list(out.values())


def _receipt_no(action: str) -> int:
    try:
        return int(action.split(":", 1)[1])
    except (IndexError, ValueError):
        raise ValueError("Which receipt?") from None


@staff_member_required
def purchase_detail(request, pk):
    purchase = get_object_or_404(Purchase.objects.select_related("supplier"), pk=pk)
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action in ("respread", "costs"):
            _correct_costs(request, purchase, action)
            return redirect("inventory:purchase", pk=pk)
        if purchase.status == Purchase.Status.VOID:
            messages.warning(request, "This purchase is void.")
            return redirect("inventory:purchase", pk=pk)
        has_stock = StockBatch.objects.filter(purchase_line__purchase=purchase).exists()
        if action == "delete":
            if has_stock or not purchase.is_open:
                messages.warning(request, "Part of this purchase is in stock, so it can't be deleted.")
                return redirect("inventory:purchase", pk=pk)
            number = purchase.number
            back = part_out.undo(purchase, user=request.user) if part_out.is_part_out(purchase) else 0
            purchase.delete()
            messages.success(request, f"Purchase #{number} deleted. Nothing was in stock yet."
                             + (f" {back} set{'s' if back != 1 else ''} went back in stock." if back else ""))
            return redirect("inventory:add")
        if action.startswith("splitqty:"):
            _save_lines(purchase, request.POST)
            _, line_id, qty = (action.split(":") + ["", ""])[:3]
            line = purchase.lines.filter(pk=int(line_id) if line_id.isdigit() else 0).first()
            try:
                if line is None or not qty.strip().isdigit():
                    raise part_out.PartOutError("Say how many pieces go on the new line")
                new = part_out.split_quantity(line, int(qty))
            except part_out.PartOutError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, f"{line.item.label}: split into {line.quantity} and "
                                          f"{new.quantity}. Give the new line its own bin, or part it out.")
                landed.apply_auto(purchase, user=request.user)
            return redirect(reverse("inventory:purchase", args=[pk]) + "#receipts")
        if action.startswith("split:") or action.startswith("splitfigs:"):
            kind, _, ref = action.partition(":")
            _save_lines(purchase, request.POST)  # keep what was typed on the page
            if not purchase.price_source:  # the new parts get prices like a part-out (in the background too)
                purchase.price_source = InventorySettings.current().part_out_price_source
                purchase.price_fallback = InventorySettings.current().part_out_price_fallback
                purchase.save(update_fields=["price_source", "price_fallback"])
            waiting = purchase.lines.filter(stock_batch__isnull=True).select_related("item", "purchase")
            if kind == "split":
                todo = list(waiting.filter(pk=int(ref) if ref.isdigit() else 0))
            else:
                todo = list(waiting.filter(receipt_no=int(ref) if ref.isdigit() else 0, item__item_type="M"))
            done = parts_made = 0
            track = progress.tracker(request)
            track(done=0, total=len(todo[:50]), text="Items parted out")
            try:
                for line in todo[:50]:
                    parts_made += part_out.split_line(line)
                    done += 1
                    track(done=done)
            except part_out.PartOutError as exc:
                messages.error(request, str(exc))
            if done:
                left = len(todo) - done
                msg = (f"{done} item{'s' if done != 1 else ''} parted out into {parts_made} part "
                       f"line{'s' if parts_made != 1 else ''}." + (f" {left} more: click again." if left else ""))
                if InventorySettings.current().part_out_auto_prices:  # Yves 5 Dec: prices right away, with the bar
                    try:
                        priced, unpriced = part_out.fetch_prices(purchase, calls=200, progress=track)
                        msg += f" {priced} new part{'s' if priced != 1 else ''} priced from BrickLink."
                        if unpriced:
                            msg += f" {unpriced} still without a price: BeSync keeps fetching in the background."
                    except part_out.PartOutError as exc:
                        msg += f" Prices not fetched: {exc}"
                messages.success(request, msg)
                landed.apply_auto(purchase, user=request.user)
            return redirect(reverse("inventory:purchase", args=[pk]) + "#receipts")
        if action == "fetchprices":
            try:
                priced, left = part_out.fetch_prices(purchase, progress=progress.tracker(request))
            except part_out.PartOutError as exc:
                messages.error(request, str(exc))
            else:
                msg = f"{priced} new part{'s' if priced != 1 else ''} got a selling price from BrickLink."
                if left:
                    msg += (f" {left} still without one: click again to fetch more, or type the price on the line.")
                messages.success(request, msg)
            return redirect(reverse("inventory:purchase", args=[pk]) + "#receipts")
        if action == "allpartout":
            n = purchase.lines.filter(stock_batch__isnull=True, item__item_type="S").update(
                for_part_out=True)
            messages.success(request, f"{n} set line{'s' if n != 1 else ''} marked to part out: in stock they wait in "
                                      "a part-out lot, never for sale.")
            return redirect(reverse("inventory:purchase", args=[pk]) + "#receipts")
        try:
            if action in ("receipt", "sheetfix") and purchase.status == Purchase.Status.IMPORTED:
                raise ValueError("This purchase came from Bricqer; start a new purchase for new stock")
            if action == "sheetfix":
                return _receive_sheet(request, purchase, _fixed_rows(request))
            if action == "order":
                return _receive_order(request, purchase, new=False)
            if action == "invoice":
                return _receive_invoice(request, purchase, new=False)
            if action == "addline:new":  # a new receipt, started with a line typed by hand
                no = _add_line(purchase, request.POST, "nlnew", None)
                landed.apply_auto(purchase, user=request.user)
                messages.success(request, f"Receipt {no} added with 1 line. Add more lines at the bottom of it.")
                return redirect(f"{reverse('inventory:purchase', args=[pk])}#r{no}")
            if action == "receipt":
                upload = request.FILES.get("file")
                sheet = _sheet_rows(request)
                if sheet is not None:
                    return _receive_sheet(request, purchase, sheet)
                rows = parse_bsx(upload.read())
                no = add_receipt(purchase, rows)
                landed.apply_auto(purchase, user=request.user)
                messages.success(request, f"Receipt {no} added: {len(rows)} lines, "
                                          f"{sum(r.quantity for r in rows):,} pieces. Nothing is in stock yet.")
                return redirect(f"{reverse('inventory:purchase', args=[pk])}#r{no}")
            preview = _save_purchase(request, purchase, has_stock)
            if preview is not None:
                return preview
            if action == "spread":
                allocate_by_price(purchase)
                messages.success(request, f"Invoice spread over the lines not in stock yet "
                                          f"{landed.key_label(landed.spread_key(purchase))}.")
            elif action.startswith("dropreceipt:"):
                no = _receipt_no(action)
                lines = purchase.lines.filter(receipt_no=no)
                if lines.filter(stock_batch__isnull=False).exists():
                    raise ValueError(f"Receipt {no} is (partly) in stock, so it can't be removed")
                if purchase.extra_costs.filter(receipt_no=no).exists():
                    raise ValueError(f"Receipt {no} carries an extra cost: move or remove that cost first")
                n = lines.delete()[0]
                landed.apply_auto(purchase, user=request.user)
                messages.success(request, f"Receipt {no} removed ({n} lines).")
            elif action.startswith("post:") or action == "post":
                no = _receipt_no(action) if action != "post" else None
                lots = post_receipt(purchase, no, user=request.user)
                purchase.refresh_from_db()
                done = purchase.status == Purchase.Status.POSTED
                held = sum(1 for lot in lots if not lot.is_listed)
                what = f"Receipt {no}" if no else f"Purchase #{purchase.number}"
                messages.success(request, f"{what} is in stock: {len(lots)} lot{'s' if len(lots) != 1 else ''}."
                                 + (f" {held} wait in the stockroom until you press Publish." if held else "")
                                 + ("" if done else " The other receipts are still waiting."))
            elif action.startswith("addline:"):
                no = _receipt_no(action)
                if not purchase.lines.filter(receipt_no=no).exists():
                    raise ValueError(f"There is no receipt {no}")
                _add_line(purchase, request.POST, f"nl{no}", no)
                landed.apply_auto(purchase, user=request.user)
                line = purchase.lines.order_by("-id").first()
                messages.success(request, f"Line added to receipt {no}: {line.quantity} × {line.item.item_type} "
                                          f"{line.item.number}" + (f" {line.color.name}" if line.color_id else "") + ".")
                return redirect(f"{reverse('inventory:purchase', args=[pk])}#line{line.pk}")
            elif action.startswith("putaway:") or action.startswith("unputaway:"):  # a check mark only
                line = purchase.lines.filter(pk=_receipt_no(action), stock_batch__isnull=True).first()
                if line is None:
                    raise ValueError("That line is already in stock")
                done = action.startswith("putaway:")
                if (line.put_away_at is not None) != done:
                    line.put_away_at = timezone.now() if done else None
                    line.save(update_fields=["put_away_at", "updated_at"])
                if request.headers.get("x-requested-with") == "fetch":  # the page stays where it is
                    return JsonResponse({"ok": True, "line": line.pk, "put_away": done})
                return redirect(f"{reverse('inventory:purchase', args=[pk])}#line{line.pk}")
            elif action.startswith("publish:"):
                no = _receipt_no(action)
                n = publish_receipt(purchase, no)
                messages.success(request, f"Receipt {no}: {n} lot{'s' if n != 1 else ''} out of the stockroom and on sale.")
            else:
                messages.success(request, "Saved.")
        except (ValueError, PostingError, CostError, BrickStoreError, SheetError, OrderImportError,
                InvoiceError) as exc:
            messages.warning(request, str(exc))
        return redirect("inventory:purchase", pk=pk)

    lines = _line_rows(purchase)
    plan = landed.compute(purchase)
    costs = plan.by_line()
    for line in lines:
        line.plan = costs.get(line.pk) or landed.LineCost(line, line.price_paid, False, Decimal(0), None)
    included = [l for l in lines if l.included]
    total_cost = plan.total_eur
    sell = sum(((l.sell_price if l.sell_price is not None else (l.lot.price if l.lot else 0)) * l.quantity
                for l in included), Decimal(0))
    with_batch = [l for l in lines if l.has_batch and l.included]
    waiting = [l for l in included if not l.has_batch]
    receipts = _receipts(purchase, lines)
    shown = columns.purchase_for_user(settings_for(request.user))
    has_sources = purchase.part_out_sources.exists()
    _lot_figures(lines, {c.key for c in shown})
    for r in receipts:  # part-outs: no paid/cost before the pieces are in stock (the set's cost is spread)
        r["columns"] = [c for c in shown if not (c.key in ("paid", "cost") and has_sources and not r["received_at"])]
        r["colkeys"] = {c.key for c in r["columns"]}
        counts = {}
        for l in r["lines"]:
            key = (l.color_id, l.color.name if l.color_id else "No colour", l.color.rgb if l.color_id else "")
            counts[key] = counts.get(key, 0) + 1
        r["colors"] = sorted(((cid, name, rgb, n) for (cid, name, rgb), n in counts.items()), key=lambda c: (-c[3], c[1]))
        r["done"] = sum(1 for l in r["lines"] if l.has_batch or l.put_away_at)
        sec_count = {}
        for l in r["lines"]:
            sec_count[l.section] = sec_count.get(l.section, 0) + 1
        prev = ""
        for l in r["lines"]:  # a heading row where a section starts
            l.section_head = (dict(part_out.SECTIONS)[l.section], sec_count[l.section]) if l.section and l.section != prev else None
            prev = l.section
        r["checked"] = sum(1 for l in r["lines"] if l.included and not l.has_batch and l.put_away_at)
    return render(request, "inventory/purchase.html", {
        "chooser": columns.chooser(shown, purchase=True), "next": request.get_full_path(),
        "line_types": ADD_LINE_TYPES, "color_names": Color.objects.exclude(pk=0).order_by("name").values_list("name", flat=True),
        "waiting_receipts": sum(1 for r in receipts if r["waiting"]),
        "purchase": purchase, "is_open": purchase.is_open, "is_draft": purchase.status == Purchase.Status.DRAFT,
        "lines": lines, "receipts": receipts, "can_correct": bool(with_batch),
        "has_stock": bool(with_batch), "waiting": len(waiting),
        "can_add": purchase.status in (*OPEN, Purchase.Status.POSTED),
        "spread_label": landed.key_label(plan.key), "plan": plan, "goods": plan.goods,
        "extras": purchase.extra_costs.all(), "extra_kinds": PurchaseCost.Kind.choices,
        "currencies": CURRENCIES, "spread_keys": InventorySettings.CostSpread.choices,
        "default_key": InventorySettings.current().get_cost_spread_display(),
        "foreign": purchase.currency != "EUR", "order_kinds": list(marketplace_orders.LABELS.items()),
        "markup": ((excl_vat(sell) - total_cost) / total_cost * 100) if sell and total_cost else None,
        "stockroom_first": not InventorySettings.current().new_lots_listed,
        "batch_total": sum((l.stock_batch.quantity_received * (l.stock_batch.unit_cost or 0) for l in with_batch), Decimal(0)),
        "units": sum(l.quantity for l in included), "total_cost": total_cost, "sell_value": sell,
        "new_lots": sum(1 for l in waiting if l.lot is None),
        "no_cost": sum(1 for l in waiting if l.plan.cost is None),
        "no_price": sum(1 for l in waiting if l.lot is None and l.sell_price is None and not l.for_part_out),
        "difference": (purchase.invoice_total - plan.goods) if purchase.invoice_total is not None else None,
        "suppliers": Supplier.objects.values_list("name", flat=True), "drafts": _drafts(),
        "sources": purchase.part_out_sources.select_related("batch__lot__item", "batch__purchase_line__purchase__supplier"),
        "partable": set(part_out.PARTABLE),
        "sets_waiting": 0 if purchase.part_out_sources.exists() else sum(1 for l in waiting if l.item.item_type == "S"),
        "sets_marked": sum(1 for l in waiting if l.item.item_type == "S" and l.for_part_out),
        "price_source": dict(part_out.PRICE_SOURCES).get(purchase.price_source or "smart"),
        "auto_prices": bool(purchase.price_source) and InventorySettings.current().part_out_auto_prices,
        "auto_prices_setting": InventorySettings.current().part_out_auto_prices,
        "price_progress": _price_progress(purchase),
        "price_fallback": dict(part_out.FALLBACKS).get(purchase.price_fallback) if purchase.price_fallback else "",
    })


@staff_member_required
def progress_view(request):
    """How far a long request has got: {done, total, text} for the please-wait bar."""
    return JsonResponse(progress.read(request.GET.get("key", "")))


@staff_member_required
def purchase_prices(request, pk):
    """The background BrickLink price fetch, as the purchase page polls it: how many new lots have a price, and
    the prices so far (the page fills them in without a reload)."""
    purchase = get_object_or_404(Purchase, pk=pk)
    lines = [l for l in part_out.new_lines(purchase) if not l.for_part_out]
    priced = {l.pk: f"{l.sell_price:.2f}" for l in lines if l.sell_price is not None}
    return JsonResponse({"priced": len(priced), "total": len(lines), "prices": priced})


@staff_member_required
def part_out_view(request):
    """Inventory › Part out: tick sets (in stock or still waiting on a purchase, from any purchase), choose how, and
    BeSync opens a part-out purchase with every part, its cost spread from what the sets cost."""
    query = request.GET.get("q", "").strip()
    if request.method == "POST":
        picks = []
        for key, value in request.POST.items():
            if key[:1] in ("b", "l") and key[1:].isdigit() and value.strip():
                try:
                    qty = int(value)
                except ValueError:
                    continue
                if qty <= 0:
                    continue
                if key[0] == "b":
                    batch = StockBatch.objects.filter(pk=int(key[1:])).select_related("lot__item").first()
                    if batch:
                        picks.append(part_out.Pick(qty, batch=batch))
                else:
                    line = PurchaseLine.objects.filter(pk=int(key[1:])).select_related("item", "purchase").first()
                    if line:
                        picks.append(part_out.Pick(qty, line=line))
        # N or U for every part; "set" (or nothing) = each set's parts get that set's condition (Yves 5 Dec)
        chosen = request.POST.get("default_condition") if request.POST.get("default_condition") in ("N", "U") else ""
        try:
            counts = {}  # {condition: {set item: number of sets}}
            for p in picks:
                cond = chosen or p.condition
                counts.setdefault(cond, {})
                counts[cond][p.item] = counts[cond].get(p.item, 0) + p.quantity
            if not counts:
                raise part_out.PartOutError("Tick at least one set and say how many to part out")
            post = request.POST
            figs = post.get("figs") if post.get("figs") in dict(part_out.SPLITS) else "whole"
            track = progress.tracker(request)
            how = part_out.section_choices(data=post)
            found = {cond: part_out.sectioned(sets, figs=figs, progress=track, how=how,
                                              instructions=bool(post.get("instructions")), box=bool(post.get("box")))
                     for cond, sets in sorted(counts.items())}
            source = post.get("price_source") if post.get("price_source") in dict(part_out.PRICE_SOURCES) else "smart"
            fallback = post.get("price_fallback") if post.get("price_fallback") in dict(part_out.FALLBACKS) else ""
            decimals = 3 if post.get("decimals") == "3" else 2
            purchase = part_out.start(picks, description=post.get("description", "").strip(), user=request.user)
            purchase.price_source, purchase.price_fallback = source, fallback
            purchase.new_lots_listed = not post.get("stockroom")
            purchase.save(update_fields=["price_source", "price_fallback", "new_lots_listed"])
        except part_out.PartOutError as exc:
            messages.error(request, str(exc))
            return redirect(reverse("inventory:part_out") + (f"?q={query}" if query else ""))
        rows = []
        for section, _label in part_out.SECTIONS:  # counterparts, extras, alternates after the parts, not ticked
            for cond, by_section in found.items():
                if by_section.get(section):
                    rows += part_out.sheet_rows(by_section[section], cond, source=source, fallback=fallback,
                                                decimals=decimals, section=section,
                                                comments=post.get("lot_comments", "").strip()[:500])
        for n, row in enumerate(rows, start=1):
            row.line = n
        return _receive_sheet(request, purchase, rows)
    picked_batch = {int(x) for x in request.GET.getlist("batch") if x.isdigit()}
    picked_line = {int(x) for x in request.GET.getlist("line") if x.isdigit()}
    show_all = request.GET.get("show") == "all"
    batches, lines = part_out.in_stock(query), part_out.waiting(query)
    marked = {"batches": batches.filter(lot__for_part_out=True), "lines": lines.filter(for_part_out=True)}
    counts = {"marked": marked["batches"].count() + marked["lines"].count(), "all": batches.count() + lines.count()}
    if not show_all:  # Yves 4 Dec: sets not marked to part out only on demand (or when picked from their lot)
        batches = batches.filter(Q(lot__for_part_out=True) | Q(pk__in=picked_batch))
        lines = lines.filter(Q(for_part_out=True) | Q(pk__in=picked_line))
    return render(request, "inventory/part_out.html", {
        "q": query, "lines": lines[:300], "show_all": show_all, "counts": counts,
        "batches": sorted(batches[:300], key=lambda b: (not b.lot.for_part_out, b.lot.item.number)),
        "picked_batch": picked_batch, "picked_line": picked_line, "drafts": _drafts(),
        "open_part_outs": Purchase.objects.filter(part_out_sources__isnull=False, status__in=OPEN).distinct(),
        "splits": [(v, label, part_out.SPLIT_HINTS[v]) for v, label in part_out.SPLITS], "price_sources": part_out.PRICE_SOURCES, "fallbacks": part_out.FALLBACKS,
        "section_kinds": _section_kinds(), "section_how": part_out.section_choices(),
        "defaults": InventorySettings.current(),
    })


def _correct_costs(request, purchase, action):
    """A purchase in stock: correct line costs one by one, or spread a total again by selling price."""
    reason = request.POST.get("reason", "").strip()
    try:
        if action == "respread":
            n = respread_purchase(purchase, _money(request.POST.get("total")), reason=reason, user=request.user)
            messages.success(request, f"Costs spread again by selling price: {n} batch{'es' if n != 1 else ''} changed.")
        elif action == "costs":
            batches = {b.purchase_line_id: b for b in StockBatch.objects.filter(purchase_line__purchase=purchase)}
            n = 0
            for line_id, batch in batches.items():
                raw = request.POST.get(f"c{line_id}")
                if raw is None or not raw.strip():
                    continue
                n += correct_batch_cost(batch, _money(raw), reason=reason, user=request.user)
            messages.success(request, f"{n} cost{'s' if n != 1 else ''} corrected." if n else "No cost changed.")
        else:
            messages.warning(request, "This purchase is in stock; only its costs can be corrected.")
    except (ValueError, CostError) as exc:
        messages.warning(request, str(exc))


CURRENCIES = ["EUR", "USD", "GBP", "CHF", "DKK", "SEK", "NOK", "PLN", "CZK", "HUF", "CAD", "AUD", "JPY"]


def _save_purchase(request, purchase: Purchase, has_stock: bool):
    """Save the card, the lines not in stock and the extra costs, then work out the fair costs again.

    When the person changed an amount (invoice, extra costs, currency, rate, key, price paid) and that changes costs
    already in stock, nothing is saved yet: a preview shows old and new cost per lot and asks why (the reason is
    logged on each correction). Other costs in stock that follow (a receipt joins the shipping) are logged without
    asking. Returns the preview page, or None when saved."""
    data = request.POST
    reason = data.get("change_reason", "").strip() or data.get("total_reason", "").strip()
    try:
        return _save_purchase_atomic(request, purchase, has_stock, reason)
    except landed.NeedsReason as ask:  # rolled back: show the effect first
        purchase.refresh_from_db()
        return _preview(request, purchase, ask.changes)


@transaction.atomic
def _save_purchase_atomic(request, purchase, has_stock, reason):
    data = request.POST
    before = landed.money_state(purchase)
    old_total = purchase.invoice_total
    _save_header(data, purchase)
    if purchase.is_open:
        _save_lines(purchase, data)
    _save_extras(purchase, data)
    if has_stock and purchase.invoice_total != old_total and purchase.invoice_total is not None:
        purchase.lines.filter(included=True).update(price_paid=None)  # a new invoice: spread it again over all
    plan = landed.compute(purchase)
    changes = plan.changes()
    asked = landed.money_state(purchase) != before
    if changes and asked and not reason:
        raise landed.NeedsReason(changes)
    if purchase.status == Purchase.Status.IMPORTED and not asked:
        return None
    if changes and plan.problems:
        raise ValueError(" ".join(plan.problems))
    n = landed.apply(plan, reason=reason if asked else landed.AUTO_REASON, user=request.user)
    if n and asked:
        messages.info(request, f"Costs in stock changed for {n} batch{'es' if n != 1 else ''}, logged with your reason.")
    return None


def _preview(request, purchase, changes):
    """Costs in stock would change: show the effect per lot first, with the form sent again on Confirm."""
    keep = [(k, v) for k, values in request.POST.lists() if k not in ("csrfmiddlewaretoken", "change_reason")
            for v in values]
    return render(request, "inventory/purchase_preview.html", {
        "purchase": purchase, "changes": changes, "keep": keep, "drafts": _drafts(),
        "old_total": sum((c["old"] * c["batch"].quantity_received for c in changes), Decimal(0)),
        "new_total": sum((c["new"] * c["batch"].quantity_received for c in changes), Decimal(0)),
        "profit": sum((c["profit"] for c in changes), Decimal(0)),
        "sold": sum(c["sold"] for c in changes),
    })


def _save_header(data, purchase: Purchase) -> None:
    """The purchase card can change at any time; costs follow in _save_purchase."""
    supplier = data.get("supplier", "").strip()
    purchase.supplier = Supplier.objects.get_or_create(name=supplier)[0] if supplier else None
    purchase.description = data.get("description", "").strip()[:300]
    purchase.purchase_date = date.fromisoformat(data["purchase_date"]) if data.get("purchase_date") else None
    purchase.supplier_order_no = data.get("supplier_order_no", "").strip()[:100]
    purchase.invoice_no = data.get("invoice_no", "").strip()[:100]
    purchase.notes = data.get("notes", "").strip()
    purchase.invoice_total = _money(data.get("invoice_total"))
    if "currency" in data:
        currency = data.get("currency", "EUR").upper()
        purchase.currency = currency if currency in CURRENCIES else "EUR"
        rate = _money(data.get("fx_rate"))
        purchase.fx_rate = None if purchase.currency == "EUR" or not rate else rate
    if "cost_spread" in data:
        key = data.get("cost_spread", "")
        purchase.cost_spread = key if key in InventorySettings.CostSpread.values else ""
    purchase.save()


def _save_lines(purchase: Purchase, data) -> None:
    """The lines not in stock yet; lines in stock change only through Correct costs."""
    by_id = {l.pk: l for l in purchase.lines.filter(stock_batch__isnull=True)}
    for raw in data.getlist("line"):
        line = by_id.get(int(raw)) if raw.isdigit() else None
        if line is None:
            continue
        new = {
            "price_paid": _money(data.get(f"c{line.pk}")) if f"c{line.pk}" in data else line.price_paid,
            "sell_price": _money(data.get(f"p{line.pk}")),
            "location_code": ", ".join(rules.codes(data.get(f"l{line.pk}", "")))[:100],
            "included": data.get(f"i{line.pk}") == "1",
            "for_part_out": data.get(f"po{line.pk}") == "1" if line.item.item_type in part_out.PARTABLE else False,
        }
        if any(getattr(line, k) != v for k, v in new.items()):
            for k, v in new.items():
                setattr(line, k, v)
            line.save(update_fields=list(new) + ["updated_at"])


def _save_extras(purchase: Purchase, data) -> None:
    """Extra cost rows: x<id>_amount etc. for the existing ones (empty amount or x<id>_del removes it), xnew_* adds."""
    receipts = set(purchase.lines.values_list("receipt_no", flat=True))

    def read(prefix):
        amount = _money(data.get(f"{prefix}_amount"))
        kind = data.get(f"{prefix}_kind", "")
        raw = data.get(f"{prefix}_receipt", "")
        receipt = int(raw) if raw.isdigit() else None
        if receipt is not None and receipt not in receipts:
            raise ValueError(f"There is no receipt {receipt}")
        return {"amount": amount, "kind": kind if kind in PurchaseCost.Kind.values else PurchaseCost.Kind.OTHER,
                "description": data.get(f"{prefix}_description", "").strip()[:200], "receipt_no": receipt}

    for cost in purchase.extra_costs.all():
        if f"x{cost.pk}_amount" not in data:
            continue
        new = read(f"x{cost.pk}")
        if new["amount"] is None or data.get(f"x{cost.pk}_del") == "1":
            cost.delete()
            continue
        if any(getattr(cost, k) != v for k, v in new.items()):
            for k, v in new.items():
                setattr(cost, k, v)
            cost.save()
    if "xnew_amount" in data:
        new = read("xnew")
        if new["amount"] is not None:
            PurchaseCost.objects.create(purchase=purchase, **new)


PRICING_TABS = [("changes", "Changes"), ("up", "Goes up"), ("down", "Goes down"), ("skipped", "No suggestion")]
PRICING_TYPES = [("", "All types"), ("P", "Parts"), ("M", "Minifigs"), ("S", "Sets"), ("other", "Other")]
POINT_ROWS = 5


def _points_from_post(post, prefix: str) -> list[list]:
    points = []
    for i in range(POINT_ROWS):
        months, pct = post.get(f"{prefix}_m{i}", "").strip(), post.get(f"{prefix}_p{i}", "").strip()
        if not months and not pct:
            continue
        try:
            m, p = float(months.replace(",", ".")), float(pct.replace(",", ".").replace("+", ""))
        except ValueError:
            raise ValueError(f"Row {i + 1}: enter months and a % as numbers") from None
        if m <= 0:
            raise ValueError(f"Row {i + 1}: months must be more than 0")
        if not -90 <= p <= 300:
            raise ValueError(f"Row {i + 1}: keep the % between -90 and +300")
        points.append([m, p])
    if len(points) < 2:
        raise ValueError("Give at least two points")
    if len({m for m, _ in points}) != len(points):
        raise ValueError("Each months value can be used once")
    return sorted(points)


def _num(n):
    return int(n) if float(n).is_integer() else n


def _store_smart(lot):
    from . import repricing

    repricing.store(repricing.run(lots=Lot.objects.filter(pk=lot.pk), ignore_lock=True).suggestions)


def _smart_price(lot):
    """The price formula's suggestion for this lot (the 'smart price'), with how it got there."""
    from . import repricing
    from .models import PricingFormula

    formula = PricingFormula.current()
    s = repricing.run(formula, lots=Lot.objects.filter(pk=lot.pk), ignore_lock=True).suggestions
    if not s:
        return None
    s = s[0]
    s.market_label = dict(market.MARKETS).get(s.guide.market if s.guide else formula.market, "")
    s.markup = formula.min_markup_pct
    s.sell_through = (round(100 * s.guide.sold_qty / (s.guide.sold_qty + s.guide.stock_qty))
                      if s.guide and (s.guide.sold_qty + s.guide.stock_qty) else None)
    return s


@staff_member_required
def pricing(request):
    """The price formula: its settings, what it would change, and applying it to the lots BeSync manages."""
    import csv

    from django.http import HttpResponse

    from . import repricing
    from .models import PricingFormula

    formula = PricingFormula.current()
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "formula":
                market_choice = request.POST.get("market", "")
                if market_choice not in dict(market.MARKETS):
                    raise ValueError("Unknown market")
                formula.market = market_choice
                formula.parts_points = _points_from_post(request.POST, "parts")
                formula.figs_sets_points = _points_from_post(request.POST, "figs")
                formula.min_sales = _whole(request.POST.get("min_sales"), "Minimum sales")
                formula.min_markup_pct = _money(request.POST.get("min_markup_pct")) or Decimal(0)
                formula.min_piece_price = _money(request.POST.get("min_piece_price")) or Decimal("0.01")
                formula.daily_refresh_calls = _whole(request.POST.get("daily_refresh_calls"), "Calls per night")
                if formula.daily_refresh_calls > 4000:
                    raise ValueError("BrickLink allows 5,000 calls a day and BeSync keeps 1,000 for orders and stock")
                formula.save()
                repricing.store_all(formula)
                messages.success(request, "Price formula saved.")
            elif action == "apply":
                if request.POST.get("backup"):
                    backup.make(note="Before applying the price formula", user=request.user.get_username())
                result = repricing.run(formula)
                done = repricing.apply(result.changes)
                repricing.store_all(formula)
                messages.success(request, f"{done:,} lot price{'s' if done != 1 else ''} changed; "
                                          "the marketplaces get them with the next sync.")
        except ValueError as exc:
            messages.warning(request, str(exc))
        return redirect(reverse("inventory:pricing") + ("#formula" if action == "formula" else ""))

    result = repricing.run(formula)
    if request.GET.get("export") == "bricqer":
        from apps.channels.pricing import BRICQER_MARKUP

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="besync-price-formula-for-bricqer.csv"'
        w = csv.writer(response)
        w.writerow(["Definition #", "Item Type", "Item ID", "Color ID", "Condition", "Current price", "New price"])
        for s in result.changes:
            lot = s.lot
            if lot.managed_by != Lot.ManagedBy.BRICQER or not lot.bricqer_definition_no:
                continue
            factor = 1 + BRICQER_MARKUP / 100
            w.writerow([lot.bricqer_definition_no, lot.item.get_item_type_display(), lot.item.number, lot.color_id,
                        lot.condition, f"{lot.price / factor:.2f}", f"{s.price / factor:.2f}"])
        return response

    tab = request.GET.get("tab") if request.GET.get("tab") in dict(PRICING_TABS) else "changes"
    kind = request.GET.get("type") if request.GET.get("type") in dict(PRICING_TYPES) else ""

    def type_ok(s):
        t = s.lot.item.item_type
        return not kind or (t == kind if kind != "other" else t not in ("P", "M", "S"))

    groups = {
        "changes": [s for s in result.changes],
        "up": [s for s in result.changes if s.price > s.lot.price],
        "down": [s for s in result.changes if s.price < s.lot.price],
        "skipped": [s for s in result.suggestions if s.skipped],
    }
    rows = [s for s in groups[tab] if type_ok(s)]
    if tab == "skipped":
        rows.sort(key=lambda s: (s.skipped, s.lot.item.number))
    else:
        rows.sort(key=lambda s: -abs(s.change_pct or 0))
    page = Paginator(rows, PER_PAGE).get_page(request.GET.get("page"))
    for s in page.object_list:
        s.image = image_url(s.lot.item, s.lot.color_id)
    changes = result.changes
    own = [s for s in changes if s.lot.managed_by == Lot.ManagedBy.OWN]
    value_now = sum((s.lot.qty * s.lot.price for s in changes), Decimal(0))
    value_new = sum((s.lot.qty * s.price for s in changes), Decimal(0))

    def rows_of(points):
        pts = [[_num(m), _num(p)] for m, p in points]
        return pts + [["", ""]] * (POINT_ROWS - len(pts))

    todo = len(repricing.refresh_queue(formula))
    return render(request, "inventory/pricing.html", {
        "formula": formula, "markets": market.MARKETS, "market_label": dict(market.MARKETS).get(formula.market),
        "parts_rows": rows_of(formula.parts_points), "figs_rows": rows_of(formula.figs_sets_points),
        "page": page, "tab": tab, "kind": kind, "types": PRICING_TYPES,
        "tabs": [(k, label, len([s for s in groups[k] if type_ok(s)])) for k, label in PRICING_TABS],
        "total": len(result.suggestions), "n_changes": len(changes), "n_up": len(groups["up"]),
        "n_down": len(groups["down"]), "own": len(own), "bricqer": len(changes) - len(own),
        "value_now": value_now, "value_new": value_new,
        "waiting": result.count("no price guide yet"), "few": result.count("too few sales"),
        "locked": result.count("locked"), "todo": todo,
        "nights": -(-todo * 2 // formula.daily_refresh_calls) if formula.daily_refresh_calls else None,
        "drafts": _drafts(),
    })
