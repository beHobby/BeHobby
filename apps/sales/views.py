import json
from datetime import datetime
from decimal import Decimal
from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.contrib.admin.views.decorators import staff_member_required
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import picker, picking
from apps.inventory.models import Location
from apps.inventory.services import InsufficientStock

from .models import OrderLine, PickerSettings, PickSession, SalesOrder, Shipment


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Same list as SBBFact, so payments match the bookkeeping.
PAYMENT_METHODS = ["Unknown", "Bank transfer", "Cash", "Debit card", "Credit card", "Direct debit", "Online",
                   "Bancontact", "iDEAL", "Bancontact Pay", "PayPal", "Ecocheque", "Bitcoin", "Gift voucher",
                   "Payment difference", "Internal offset"]
STAGES = [("waiting", "Waiting for payment"), ("on_hold", "On hold"), ("to_pick", "To be picked"),
          ("to_pack", "To pack"), ("packed", "To ship")]


@staff_member_required
def orders(request):
    if request.method == "POST":
        session = picker.start(request.POST.getlist("order"), request.user)
        if session is None:
            messages.warning(request, "Choose at least one paid order with something left to pick.")
            return redirect("sales:orders")
        return redirect("sales:pick", pk=session.pk)
    groups = picker.order_groups(request.user)
    open_picks = PickSession.objects.filter(finished_at=None).order_by("-started_at")[:5]
    channels = sorted({str(c.order.channel) for cards in groups.values() for c in cards})
    return render(request, "sales/orders.html", {
        "groups": groups, "open_picks": open_picks, "channels": channels, "stages": STAGES,
        "missing": sorted(picker.missing_stock().values(), key=lambda m: (m[0].item.number, m[0].pk)),
        "stats": _month_stats() if request.user.is_superuser else None})


ARCHIVE_TABS = [("shipped", "Shipped / completed"), ("cancelled", "Cancelled"), ("purged", "Purged"), ("all", "All")]


@staff_member_required
def orders_archive(request):
    """Orders that left the order lists, per status: shipped, completed, cancelled or purged. Searchable."""
    from django.core.paginator import Paginator

    from apps.channels.models import Channel

    S = SalesOrder.Status
    done = Q(archived_at__isnull=False) | Q(status__in=[S.SHIPPED, S.COMPLETED, S.CANCELLED, S.PURGED])
    base = SalesOrder.objects.filter(done)
    tabs = {"shipped": base.filter(status__in=[S.SHIPPED, S.COMPLETED]),
            "cancelled": base.filter(status=S.CANCELLED), "purged": base.filter(status=S.PURGED), "all": base}
    tab = request.GET.get("tab") if request.GET.get("tab") in tabs else "shipped"
    qs = tabs[tab]
    q = request.GET.get("q", "").strip()
    if q:
        f = (Q(channel_order_ref__icontains=q) | Q(customer__email__icontains=q) | Q(customer__name__icontains=q)
             | Q(shipping_address__name__icontains=q) | Q(billing_address__name__icontains=q))
        if q.lstrip("#").isdigit():
            f |= Q(number=int(q.lstrip("#"))) | Q(channel_order_ref=q.lstrip("#"))
        qs = qs.filter(f)
    channel = request.GET.get("channel", "")
    if channel.isdigit():
        qs = qs.filter(channel_id=int(channel))
    qs = (qs.select_related("channel", "customer", "shipping_address__country", "billing_address__country")
          .annotate(n_lines=Count("lines"), n_items=Sum("lines__quantity")).order_by("-ordered_at", "-pk"))
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    return render(request, "sales/archive.html", {
        "page": page, "tab": tab, "tabs": [(k, label, tabs[k].count()) for k, label in ARCHIVE_TABS], "q": q,
        "channel": channel, "channels": Channel.objects.filter(pk__in=base.values("channel_id")).order_by("name")})


PICKER_SORTS = [("date", "Order date (oldest first)"), ("date_desc", "Order date (newest first)"),
                ("lots", "Most lots first"), ("platform", "Marketplace"), ("country", "Country")]


@staff_member_required
def picker_home(request):
    """The Picker page: tap the orders to pick together, with route filters (condition, bins, reverse)."""
    prefs = picker.settings_for(request.user)
    if request.method == "POST":
        if request.POST.get("action") == "route":
            prefs.condition = request.POST.get("condition") if request.POST.get("condition") in ("N", "U") else ""
            prefs.bins = request.POST.get("bins", "").strip()[:200]
            prefs.reverse_route = request.POST.get("reverse") == "1"
            prefs.save()
            return redirect(request.get_full_path())
        session = picker.start(request.POST.getlist("order"), request.user,
                               picker.parse_slots(request.POST.get("slots", "")),
                               any_open=request.POST.get("show") == "all")
        if session is None:
            messages.warning(request, "Choose at least one paid order with something left to pick.")
            return redirect(request.get_full_path())
        if request.POST.get("action") == "print":
            return redirect("sales:pick_print", pk=session.pk)
        return redirect("sales:pick", pk=session.pk)
    show = request.GET.get("show") if request.GET.get("show") in ("pickable", "all") else "pickable"
    country = request.GET.get("country", "").upper()[:2]
    sort = request.GET.get("sort") if request.GET.get("sort") in dict(PICKER_SORTS) else "date"
    q = request.GET.get("q", "").strip()
    cards = picker.picker_cards(request.user, prefs, show, country, sort, q)
    all_cards = picker.picker_cards(request.user, prefs, "all")
    return render(request, "sales/picker.html", {
        "cards": cards, "prefs": prefs, "show": show, "country": country, "sort": sort, "q": q,
        "sorts": PICKER_SORTS, "colors": json.dumps(picker.COLORS), "countries": sorted({c.order.country_code for c in all_cards if c.order.country_code}),
        "total_lots": sum(c.route_lots for c in cards),
        "total_value": sum((c.route_value for c in cards), 0),
        "total_minutes": max(round(sum(c.seconds for c in cards) / 60), 1) if cards else 0,
        "open_picks": PickSession.objects.filter(finished_at=None).order_by("-started_at").prefetch_related("orders")[:5]})


def _month_stats():
    from django.db.models import DecimalField, ExpressionWrapper, F, Sum

    now = timezone.localtime()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    orders = SalesOrder.objects.filter(ordered_at__gte=start).exclude(status=SalesOrder.Status.CANCELLED)
    lines = OrderLine.objects.filter(order__in=orders)
    revenue = lines.aggregate(v=Sum(ExpressionWrapper(F("unit_price") * F("quantity") * F("order__fx_rate"),
                                                      output_field=DecimalField())))["v"] or 0
    return {"orders": orders.count(), "items": lines.filter(lot__isnull=False).aggregate(n=Sum("quantity"))["n"] or 0,
            "revenue": revenue, "per_day": revenue / now.day}


@staff_member_required
def pick(request, pk):
    session = get_object_or_404(PickSession, pk=pk)
    if request.method == "GET" and session.finished_at is None:
        picker.come_back(session)
    prefs = picker.settings_for(request.user)
    all_steps = picker.steps(session, prefs.labels, prefs)
    step = picker.current(session, all_steps)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "finish":
            picker.finish(session)
            return redirect("sales:orders")
        if action == "stop":
            picker.finish(session)
            messages.success(request, f"{session} stopped. What was picked stays picked; "
                                      "the orders can be picked again from the Picker.")
            return redirect("sales:picker")
        if action == "leave":
            picker.leave(session)
            messages.info(request, f"{session} paused. The pick clock stops until you resume it.")
            return redirect("sales:picker")
        if step is not None and str(step.lot.pk) == request.POST.get("lot"):
            if action == "skip":
                picker.skip(session, step)
            elif action == "set_qty":
                value = _int(request.POST.get("value"))
                mode = request.POST.get("mode", "left")
                if value is None or value < 0:
                    messages.warning(request, "Enter a quantity of 0 or more.")
                else:
                    try:
                        change = picker.set_quantity(step.lot, value, mode, user=request.user)
                        messages.success(request, f"{step.item}: stock {change:+d}, now {step.lot.quantity}.")
                    except InsufficientStock as e:
                        messages.warning(request, str(e))
            else:
                picker.confirm(session, step, {
                    row.line.pk: request.POST.get(f"q{row.line.pk}", 0) for row in step.rows})
        return redirect("sales:pick", pk=session.pk)
    cards = [(o, letter, colour, picker._card(o)) for o, letter, colour in picker.session_orders(session, prefs.labels)]
    extra = {}
    if step is not None:
        moves, holding = picker.lot_log(step.lot)
        extra = {"moves": moves, "holding": holding, "links": picker.links(step.lot),
                 "stock": step.lot.quantity, "in_trays": picker.in_trays(step.lot),
                 "on_shelf": picker.in_bin(step.lot),
                 "bin_locations": list(step.lot.locations.all())}
    return render(request, "sales/pick.html", {
        "session": session, "step": step, "steps": all_steps, "cards": cards, "prefs": prefs,
        "hidden": sum(1 for s in all_steps if s.hidden and not s.done),
        "position": next((i for i, s in enumerate(all_steps, 1) if s is step), len(all_steps)), **extra,
    })


@staff_member_required
def audit(request, pk, location_pk):
    """Count every lot in a bin; differences become stock corrections. Returns to the pick."""
    session = get_object_or_404(PickSession, pk=pk)
    location = get_object_or_404(Location, pk=location_pk)
    if request.method == "POST":
        counts = {}
        for key, value in request.POST.items():
            if key.startswith("c") and _int(key[1:]) is not None and value.strip() != "":
                n = _int(value)
                if n is not None and n >= 0:
                    counts[int(key[1:])] = n
        try:
            changed = picker.audit_bin(location, counts, user=request.user)
        except InsufficientStock as e:
            messages.warning(request, str(e))
            return redirect("sales:audit", pk=pk, location_pk=location_pk)
        messages.success(request, f"Location {location.code} audited: " + (
            ", ".join(f"{lot.item.number} {chg:+d}" for lot, chg in changed) or "everything matched") + ".")
        return redirect("sales:pick", pk=pk)
    rows = [(lot, expected, picking.image_url(lot.item, lot.color_id)) for lot, expected in picker.bin_contents(location)]
    return render(request, "sales/audit.html", {"session": session, "location": location, "rows": rows})


def _vat_context() -> dict:
    from apps.core import vat as vat_rules
    from apps.core.models import Country
    from apps.sales.models import Address

    used = set(Address.objects.values_list("country_id", flat=True).distinct())
    home = vat_rules.home_country()
    countries = sorted(Country.objects.all(), key=lambda c: (not c.is_eu, c.name))
    for c in countries:  # EU, countries buyers came from and countries set up by hand first; the rest behind a link
        c.shown = (c.is_eu or c.code in used or c.code == home or bool(c.label_name) or c.margin_scheme
                   or (c.vat_rate is not None and c.vat_rate != 0))
    shown = [c for c in countries if c.shown]
    return {"countries": shown, "more_countries": [c for c in countries if not c.shown],
            "eu_count": sum(1 for c in countries if c.is_eu), "oss": vat_rules.oss_sales(),
            "own_rate": vat_rules.rate(), "home": home}


def _setting_number(raw, what, low, high, whole=False):
    from decimal import Decimal, InvalidOperation

    text = str(raw or "0").strip().replace(",", ".").replace("%", "") or "0"
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"{what}: enter a number") from None
    if not value.is_finite() or value < low or value > high or (whole and value != value.to_integral_value()):
        raise ValueError(f"{what}: enter a {'whole ' if whole else ''}number from {low} to {high}")
    return value


@staff_member_required
def picker_settings(request):
    from apps.channels.market import MARKETS  # channels depend on sales; import late

    from apps.channels import pricing as channel_pricing

    from apps.core.models import ShopProfile

    from apps.inventory.models import InventorySettings, PricingFormula
    from apps.inventory.rules import low_stock_rules

    prefs = picker.settings_for(request.user)
    shop = ShopProfile.current()
    inv = InventorySettings.current()
    if request.method == "POST" and request.POST.get("action") == "shop":
        from django.core.exceptions import ValidationError

        for f in ShopProfile.DETAILS:
            value = request.POST.get(f, "").strip()
            setattr(shop, f, value.upper() if f in ("country", "iban", "vat_number") else value)
        if shop.website and "://" not in shop.website:
            shop.website = "https://" + shop.website
        try:
            shop.full_clean(exclude=["logo", "logo_type"])
            if request.POST.get("remove_logo"):
                shop.clear_logo()
            elif request.FILES.get("logo"):
                shop.set_logo(request.FILES["logo"])
        except ValidationError as exc:
            messages.warning(request, "Not saved: " + "; ".join(
                f"{ShopProfile._meta.get_field(f).verbose_name}: {' '.join(e)}" for f, e in exc.message_dict.items()))
        except ValueError as exc:
            messages.warning(request, str(exc))
        else:
            shop.save()
            messages.success(request, "Shop saved.")
        return redirect(reverse("sales:settings") + "#shop")
    if request.method == "POST" and request.POST.get("action") == "oss":
        from apps.core import vat as vat_rules

        shop.oss_registered = request.POST.get("oss_registered") == "1"
        shop.save(update_fields=["oss_registered", "updated_at"])
        if request.POST.get("update_rates"):
            n = vat_rules.update_rates(shop.oss_registered)
            messages.success(request, f"Saved. Tax rates updated for {'OSS' if shop.oss_registered else 'no OSS'}: "
                                      f"{n} countr{'y' if n == 1 else 'ies'} changed.")
        else:
            messages.success(request, "Saved.")
        return redirect(reverse("sales:settings") + "#vat")
    if request.method == "POST" and request.POST.get("action") == "vat_countries":
        from apps.core.models import Country

        errors, changed = [], 0
        for c in Country.objects.all():
            if f"rate_{c.code}" not in request.POST:
                continue
            raw = request.POST.get(f"rate_{c.code}", "").strip()
            try:
                rate = None if raw == "" else _setting_number(raw, f"{c.name} VAT", 0, 50)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            new = (rate, request.POST.get(f"ms_{c.code}") == "1", request.POST.get(f"label_{c.code}", "").strip()[:100])
            if (None if c.vat_rate is None else Decimal(c.vat_rate), c.margin_scheme, c.label_name) != new:
                c.vat_rate, c.margin_scheme, c.label_name = new
                c.save(update_fields=["vat_rate", "margin_scheme", "label_name"])
                changed += 1
        if errors:
            messages.warning(request, "Not saved: " + "; ".join(errors))
        messages.success(request, f"Country VAT rates saved: {changed} changed." if changed
                         else "Country VAT rates: nothing changed.")
        return redirect(reverse("sales:settings") + "#vat")
    if request.method == "POST" and request.POST.get("action") == "inventory":
        p = request.POST
        if p.get("location_strategy") in InventorySettings.LocationStrategy.values:
            inv.location_strategy = p["location_strategy"]
        if p.get("new_lot_price") in InventorySettings.NewLotPrice.values:
            inv.new_lot_price = p["new_lot_price"]
        if p.get("cost_spread") in InventorySettings.CostSpread.values:
            inv.cost_spread = p["cost_spread"]
        from apps.purchasing import part_out

        if p.get("part_out_price_source") in dict(part_out.PRICE_SOURCES):
            inv.part_out_price_source = p["part_out_price_source"]
        if p.get("part_out_price_fallback", None) in dict(part_out.FALLBACKS):
            inv.part_out_price_fallback = p["part_out_price_fallback"]
        if p.get("part_out_decimals") in ("2", "3"):
            inv.part_out_decimals = int(p["part_out_decimals"])
        for field, kind in (("counterparts", "counterpart"), ("alternates", "alternate"), ("extras", "extra")):
            if p.get(f"part_out_{field}") in dict(part_out.SECTION_CHOICES[kind]):
                setattr(inv, f"part_out_{field}", p[f"part_out_{field}"])
        for name in ("uppercase_locations", "suggest_old_location", "lock_price_with_comment", "new_lots_listed",
                     "auto_fix_sync", "low_stock_alerts", "part_out_stockroom", "part_out_auto_prices"):
            setattr(inv, name, p.get(name) == "1")
        try:
            inv.safety_pct = _setting_number(p.get("safety_pct"), "Safety margin", 0, 50)
            inv.safety_min_qty = int(_setting_number(p.get("safety_min_qty"), "Safety margin from", 0, 10**6, whole=True))
            inv.archive_after_months = int(_setting_number(p.get("archive_after_months"), "Archive after", 0, 120,
                                                           whole=True))
            floor = _setting_number(p.get("price_floor"), "Price floor", 0, 1000)
            if "rule_from" in p:
                rows = []
                for start, end, parts, other in zip(p.getlist("rule_from"), p.getlist("rule_to"),
                                                    p.getlist("rule_parts"), p.getlist("rule_other")):
                    if not start.strip() and not end.strip():
                        continue
                    a = int(_setting_number(start or "0", "Low-stock rule: sell-through from", 0, 100, whole=True))
                    b = int(_setting_number(end or "100", "Low-stock rule: sell-through to", 0, 100, whole=True))
                    if a > b:
                        raise ValueError(f"Low-stock rule {a}% to {b}%: the first number must be the lowest")
                    nums = [None if not v.strip()
                            else int(_setting_number(v, "Low-stock rule", 0, 10**6, whole=True)) for v in (parts, other)]
                    rows.append([a, b, *nums])
                inv.low_stock_rules = sorted(rows, key=lambda r: (-r[0], -r[1]))
        except ValueError as exc:
            messages.warning(request, f"Not saved: {exc}")
            return redirect(reverse("sales:settings") + "#inventory")
        inv.save()
        formula = PricingFormula.current()
        if formula.min_markup_pct != floor:
            formula.min_markup_pct = floor
            formula.save(update_fields=["min_markup_pct", "updated_at"])
        messages.success(request, "Inventory settings saved.")
        return redirect(reverse("sales:settings") + "#inventory")
    if request.method == "POST" and request.POST.get("action") == "marketplace_pricing":
        try:
            changed = channel_pricing.set_percentages(
                {int(k[4:]): v for k, v in request.POST.items() if k.startswith("pct_")})
        except ValueError as exc:
            messages.warning(request, str(exc))
        else:
            messages.success(request, ("Marketplace pricing saved: " + ", ".join(changed) + ".") if changed
                             else "Marketplace pricing: nothing changed.")
        return redirect(reverse("sales:settings") + "#marketplace-pricing")
    if request.method == "POST":
        if request.POST.get("labels") in PickerSettings.Labels.values:
            prefs.labels = request.POST["labels"]
        if request.POST.get("confirm_with") in PickerSettings.Confirm.values:
            prefs.confirm_with = request.POST["confirm_with"]
        prefs.condition = request.POST.get("condition", "") if request.POST.get("condition") in ("", "N", "U") else ""
        prefs.bins = request.POST.get("bins", "").strip()[:200]
        prefs.reverse_route = request.POST.get("reverse_route") == "1"
        prefs.save()
        messages.success(request, "Settings saved.")
        return redirect(request.POST.get("next") or "sales:orders")
    return render(request, "sales/settings.html", {
        "prefs": prefs, "Labels": PickerSettings.Labels, "Confirm": PickerSettings.Confirm,
        "markets": MARKETS, "marketplaces": channel_pricing.percentages(), "shop": shop, "inv": inv,
        "location_strategies": InventorySettings.LocationStrategy.choices, "new_lot_prices": InventorySettings.NewLotPrice.choices,
        "cost_spreads": InventorySettings.CostSpread.choices, "formula": PricingFormula.current(),
        "price_sources": _part_out_choices()[0], "fallbacks": _part_out_choices()[1],
        "section_kinds": _section_kinds(),
        **_vat_context(),
        "low_rules": [list(r) for r in low_stock_rules(inv)] + [[None, None, None, None]],
        "next": request.GET.get("next", "")})


@staff_member_required
def pick_print(request, pk):
    session = get_object_or_404(PickSession, pk=pk)
    orders = picking.orders_for(session.orders.values_list("pk", flat=True))
    lines = picking.pick_list(orders)
    return render(request, "sales/pick_list.html", {
        "orders": orders, "lines": lines, "total_qty": sum(l.quantity for l in lines), "now": timezone.now()})


def _summary(lines, per_lot=None) -> dict:
    """Lots and items per condition: {"lots": (new, used, total), "items": (...)}, and the estimated picking
    time in minutes (lots in our stock x the picker's average seconds per lot, learnt from earlier picks)."""
    stats = {"N": [0, 0], "U": [0, 0]}
    for l in lines:
        cond = l.lot.condition if l.lot_id else (l.remote or {}).get("condition")
        if cond in stats:
            stats[cond][0] += 1
            stats[cond][1] += l.quantity
    out = {"lots": (stats["N"][0], stats["U"][0], stats["N"][0] + stats["U"][0]),
           "items": (stats["N"][1], stats["U"][1], stats["N"][1] + stats["U"][1])}
    if per_lot:
        def minutes(lots):
            return max(round(per_lot * lots / 60), 1) if lots else 0

        linked = {"N": 0, "U": 0}
        for l in lines:
            if l.lot_id and l.lot.condition in linked:
                linked[l.lot.condition] += 1
        out["pick_minutes"] = (minutes(linked["N"]), minutes(linked["U"]), minutes(linked["N"] + linked["U"]))
    return out


def _describe_line(line, bins) -> dict:
    """Like picking._describe, but lines not linked to a lot still get the platform's picture."""
    from types import SimpleNamespace

    d = picking._describe(line, bins)
    rd = line.remote or {}
    if not line.lot_id and rd.get("item_type") and rd.get("number"):
        d["image"] = picking.image_url(SimpleNamespace(item_type=rd["item_type"], number=rd["number"]),
                                       rd.get("color_id") or 0)
    return d


@staff_member_required
def order(request, pk):
    from apps.inventory.models import Lot

    order = get_object_or_404(SalesOrder.objects.select_related(
        "channel", "customer", "shipping_address__country", "billing_address__country",
        "pickup_point_address__country"), pk=pk)
    lines = list(order.lines.select_related("lot__item", "lot__color").order_by("id"))
    bins = picking.bins_for({l.lot_id for l in lines if l.lot_id})
    stock = dict(Lot.objects.filter(pk__in={l.lot_id for l in lines if l.lot_id}).annotate(
        q=Sum("batches__quantity_remaining")).values_list("pk", "q"))
    rows = [(l, _describe_line(l, bins), stock.get(l.lot_id)) for l in lines]
    per_lot = picker.seconds_per_lot(request.user)
    summary = _summary(lines, per_lot)
    parts = order.batch_parts()
    part_of = {p["n"]: p for p in parts}
    batches = []
    for n in sorted({l.batch for l in lines}):
        brows = [row for row in rows if row[0].batch == n]
        batches.append({"n": n, "rows": brows, "summary": _summary([r[0] for r in brows], per_lot),
                        "part": part_of.get(n)})
    found = []
    find = request.GET.get("find", "").strip()
    if find:
        found = list(Lot.objects.filter(Q(item__number__iexact=find) | Q(item__name__icontains=find))
                     .select_related("item", "color").annotate(q=Sum("batches__quantity_remaining"))
                     .filter(q__gt=0).order_by("item__number", "color__name", "condition")[:40])
    weight = sum((l.lot.item.weight_g or 0) * l.quantity for l in lines if l.lot_id)
    last_pick = order.pick_sessions.exclude(user=None).select_related("user").order_by("-started_at").first()
    username, buyer_feedback, customer_since = "", None, None
    if order.customer_id:
        from django.db.models import Min

        from . import feedback

        username = (order.customer.channel_usernames or {}).get(order.channel.kind, "")
        feedback.refresh(order.customer, order.channel)
        buyer_feedback = feedback.summary(order.customer, order.channel.kind)
        customer_since = SalesOrder.objects.filter(customer=order.customer).aggregate(m=Min("ordered_at"))["m"]
    return render(request, "sales/order.html", {
        "order": order, "rows": rows, "card": picker._card(order), "shipments": order.shipments.all(), "notes": order.messages.order_by("-at", "-id"),
        "S": SalesOrder.Status, "weight": weight, "summary": summary, "batches": batches, "parts": parts, "methods": PAYMENT_METHODS,
        "find": find, "found": found, "next_batch": max((l.batch for l in lines), default=0) + 1, "groups": picker.order_groups(request.user), "stages": STAGES, "picked_by": last_pick.user if last_pick else None,
        "username": username, "buyer_feedback": buyer_feedback, "customer_since": customer_since,
        "phone": next((a.phone for a in (order.shipping_address, order.billing_address) if a and a.phone), ""),
        "unlinked": sum(1 for l in lines if not l.lot_id),
        "earlier_orders": SalesOrder.objects.filter(customer=order.customer, ordered_at__lt=order.ordered_at).count()
        if order.customer_id else 0,
    })


@staff_member_required
@require_POST
def order_action(request, pk):
    order = get_object_or_404(SalesOrder, pk=pk)
    action = request.POST.get("action")
    if action == "pick":
        session = picker.start([order.pk], request.user)
        if session:
            return redirect("sales:pick", pk=session.pk)
        messages.warning(request, "Nothing left to pick, the order isn't paid, or it is on hold.")
    elif action in ("paid", "payment"):
        from datetime import datetime, time
        from decimal import Decimal, InvalidOperation

        from .models import Payment

        parts = {p["n"]: p for p in order.batch_parts()}
        try:
            batch = int(request.POST.get("batch") or 0) or None
        except ValueError:
            batch = None
        if batch not in parts:
            batch = None
        left = parts[batch]["outstanding"] if batch else order.outstanding
        try:
            amount = Decimal((request.POST.get("amount") or str(left)).replace(",", "."))
        except InvalidOperation:
            amount = Decimal("-1")
        method = (request.POST.get("method") or order.payment_method or "Manual").strip()[:30]
        day = request.POST.get("date") or ""
        try:
            when = timezone.make_aware(datetime.combine(datetime.fromisoformat(day).date(), time(12)))
        except (TypeError, ValueError):
            when = timezone.now()
        if amount <= 0 and action == "payment":
            messages.warning(request, "Enter an amount above 0.")
        else:
            if amount > 0:
                Payment.objects.create(order=order, provider="manual", method=method, currency=order.currency,
                                       amount=amount, paid_at=when, batch=batch)
            fields = ["updated_at"]
            if order.status == SalesOrder.Status.AWAITING_PAYMENT and order.outstanding <= 0:
                order.status = SalesOrder.Status.TO_PICK
                fields.append("status")
            if not order.paid_at:
                order.paid_at = when
                fields.append("paid_at")
            order.save(update_fields=fields)
            messages.success(request, f"Order #{order.ref} marked as paid." if amount <= 0 else
                             f"Payment of {amount:.2f} {order.currency} ({method}) recorded"
                             + (f" for batch {batch}" if batch else "") + (
                f"; {order.outstanding:.2f} still outstanding." if order.outstanding > 0 else ": fully paid."))
    elif action == "set_pickup":
        from apps.core.models import Country

        from .models import Address

        f = {k: (request.POST.get(k) or "").strip() for k in ("point_id", "point_name", "line1", "postal_code",
                                                               "city", "country")}
        code = f["country"].upper()[:2]
        if not (f["point_name"] and f["line1"] and f["postal_code"] and f["city"] and len(code) == 2):
            messages.warning(request, "Fill in the point name, street, postcode, city and country code.")
        else:
            country, _ = Country.objects.get_or_create(code=code, defaults={"name": code})
            buyer = order.billing_address
            order.shipping_address = Address.objects.create(
                name=order.buyer_name[:200] or "-", company=f["point_name"][:200], line1=f["line1"][:200],
                postal_code=f["postal_code"][:20], city=f["city"][:100], country=country,
                phone=buyer.phone if buyer else "")
            order.pickup_point_id = f["point_id"][:60]
            order.save(update_fields=["shipping_address", "pickup_point_id", "updated_at"])
            messages.success(request, f"Pick-up point saved: {f['point_name']}, {f['city']}.")
    elif action == "add_note":
        from .models import OrderMessage

        text = request.POST.get("note", "").strip()
        if text:
            OrderMessage.objects.create(order=order, kind=OrderMessage.Kind.INTERNAL, body=text[:5000],
                                        author=request.user.get_username()[:100], user=request.user,
                                        at=timezone.now())
            messages.success(request, "Internal note added. It shows while picking this order.")
    elif action == "delete_note":
        from .models import OrderMessage

        OrderMessage.objects.filter(order=order, kind=OrderMessage.Kind.INTERNAL,
                                    pk=_int(request.POST.get("note_id"))).delete()
        messages.success(request, "Internal note removed.")
    elif action == "hold":
        reason = request.POST.get("reason", "").strip()[:200] or "Pre-order"
        order.hold_reason = reason
        order.hold_until = request.POST.get("until") or None
        order.save(update_fields=["hold_reason", "hold_until", "updated_at"])
        messages.success(request, f"Order #{order.ref} is on hold: {reason}.")
    elif action == "release":
        order.hold_reason, order.hold_until = "", None
        order.save(update_fields=["hold_reason", "hold_until", "updated_at"])
        messages.success(request, f"Order #{order.ref} released: it can be picked.")
    elif action == "relink":
        from .order_import import relink_order

        n = relink_order(order)
        messages.success(request, f"{n} line{'s' if n != 1 else ''} linked to stock." if n else
                         "No more lines could be linked: the items aren't in our stock.")
    elif action == "add_item":
        from decimal import Decimal, InvalidOperation

        from apps.inventory.models import Lot

        lot = Lot.objects.filter(pk=_int(request.POST.get("lot"))).select_related("item").first()
        qty = _int(request.POST.get("quantity"))
        try:
            price = Decimal(request.POST.get("price", "").replace(",", "."))
        except InvalidOperation:
            price = None
        batch = _int(request.POST.get("batch")) or 1
        if lot is None or not qty or qty < 1 or price is None or price < 0:
            messages.warning(request, "Choose an item, a quantity of 1 or more and a price.")
        else:
            OrderLine.objects.create(order=order, lot=lot, quantity=qty, unit_price=price, batch=batch,
                                     description=(lot.item.name or lot.item.number)[:300],
                                     remote={"added_by": request.user.username})
            messages.success(request, f"Added {qty} × {lot.item.number} to batch {batch}. "
                             f"Add it on {order.channel} too, so the buyer is charged.")
    elif action == "pull":
        from apps.channels.credentials import MissingCredentials
        from apps.channels.http import ChannelUnavailable

        from .order_import import refresh_order

        try:
            refresh_order(order)
            messages.success(request, f"Order read again from {order.channel}.")
        except (ChannelUnavailable, MissingCredentials, NotImplementedError) as exc:
            messages.warning(request, f"Couldn't read the order from {order.channel}: {exc}")
    elif action == "cancel":
        from .order_import import cancel_order

        returned = cancel_order(order)
        messages.success(request, f"Order #{order.ref} cancelled" + (", stock put back." if returned else
                         ". No stock had been taken for it (Bricqer still manages the stock)."))
    elif action == "archive":
        order.archived_at = timezone.now()
        order.save(update_fields=["archived_at", "updated_at"])
        messages.success(request, f"Order #{order.ref} archived. You find it under Orders › Archive.")
        return redirect("sales:orders")
    elif action == "unarchive":
        order.archived_at = None
        order.save(update_fields=["archived_at", "updated_at"])
        messages.success(request, f"Order #{order.ref} is back in the order lists.")
    elif action == "pack":
        if picking.mark_packed([order]):
            messages.success(request, f"Order #{order.ref} packed.")
    elif action == "ship":
        weight = request.POST.get("weight_g") or None
        if picking.mark_shipped([order], tracking_number=request.POST.get("tracking", "").strip(),
                                carrier=request.POST.get("carrier", "").strip()):
            if weight:
                Shipment.objects.filter(order=order).order_by("-id").update(weight_g=int(weight))
            messages.success(request, f"Order #{order.ref} shipped.")
    elif action == "unpick":
        picker.unpick(order)
        messages.success(request, f"Order #{order.ref} set back to nothing picked.")
    return redirect("sales:order", pk=order.pk)


@staff_member_required
def address_label(request, pk):
    order = get_object_or_404(SalesOrder.objects.select_related("shipping_address__country", "channel"), pk=pk)
    return render(request, "sales/address_label.html", {"order": order})


@staff_member_required
def packing_list(request, pk):
    orders = picking.orders_for([pk])
    return render(request, "sales/packing_list.html", {"pages": picking.packing_lists(orders)})


def _status_context() -> dict:
    """What the Status tabs show (counts on the tabs too), for the Status page and the pages under it."""
    from apps.channels import status as st

    channels = st.channel_statuses()
    jobs = st.timeline()
    shown, hidden = st.split_ignored(st.problems(channels, jobs))
    return {"channels": channels, "jobs": jobs, "problems": shown, "ignored_now": hidden,
            "down": sum(1 for c in channels if c.health in ("down", "errors")),
            "bad_problems": sum(1 for p in shown if p.level == "bad"),
            "late_jobs": sum(1 for j in jobs if j["late"])}


@staff_member_required
def status(request):
    """Marketplace health, last and next sync runs, and the problems to tackle (with ignore / archive)."""
    from apps.channels import status as st
    from apps.channels.models import IgnoredAlert

    if request.method == "POST":
        if request.POST.get("action") == "ignore" and request.POST.get("key"):
            key = request.POST["key"][:200]
            now = next((p for p in st.problems() if p.key == key), None)  # the problem as it is right now
            IgnoredAlert.objects.filter(key=key, cleared_at__isnull=True).update(
                cleared_at=timezone.now(), cleared_reason="changed")
            IgnoredAlert.objects.create(
                key=key, level=(now.level if now else request.POST.get("level", ""))[:10],
                title=(now.title if now else request.POST.get("title", ""))[:300],
                detail=(now.detail if now else request.POST.get("detail", ""))[:2000],
                change=(now.change if now else "")[:200],
                note=request.POST.get("note", "").strip()[:300], ignored_by=request.user)
            messages.success(request, "Alert ignored. You find it under Ignored alerts.")
        elif request.POST.get("action") == "restore":
            IgnoredAlert.objects.filter(pk=request.POST.get("pk"), cleared_at__isnull=True).update(
                cleared_at=timezone.now(), cleared_reason="restored")
            messages.success(request, "Alert shown again.")
        return redirect(reverse("sales:status") + ("#ignored" if request.POST.get("action") == "restore" else "#problems"))
    ctx = _status_context()
    return render(request, "sales/status.html", {
        **ctx, "archive": IgnoredAlert.objects.select_related("ignored_by")[:100], "now": timezone.now()})


@staff_member_required
def status_check(request, pk):
    """One nightly marketplace check, explained: what each kind of difference means, what to do, and a CSV."""
    from django.http import HttpResponse

    from apps.channels import checkreport
    from apps.core.models import JobRun

    job = get_object_or_404(JobRun, pk=pk, name__startswith="shadow_compare:")
    channel = job.name.split(":", 1)[1]
    want = request.GET.get("download")
    if want:
        kinds = None if want == "all" else [want] if want in checkreport.KINDS else []
        name = f"besync-check-{channel}-{timezone.localtime(job.started_at):%Y%m%d}" + ("" if want == "all" else f"-{want}")
        resp = HttpResponse(checkreport.as_csv(job, kinds, request.build_absolute_uri("/")[:-1]), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{name.replace(" ", "-").replace(".", "-")}.csv"'
        return resp
    summary = job.summary or {}
    counts = summary.get("counts", {})
    data = checkreport.rows(job)
    sections = [{"key": k, "title": t, "means": m, "todo": d, "count": counts.get(k, len(data[k])),
                 "rows": data[k][:100], "more": max(0, len(data[k]) - 100)}
                for k, (t, m, d) in checkreport.KINDS.items()]
    ctx = _status_context()
    return render(request, "sales/status_check.html", {
        "down": ctx["down"], "problems": ctx["problems"], "bad_problems": ctx["bad_problems"],
        "late_jobs": ctx["late_jobs"], "back": "marketplaces" if request.GET.get("from") == "marketplaces" else "problems",
        "job": job, "channel": channel, "s": summary, "sections": sections,
        "found": [x for x in sections if x["count"]], "clean": [x for x in sections if not x["count"]],
        "total": sum(x["count"] for x in sections)})


@staff_member_required
def status_check_all(request):
    """The differences of every marketplace's last check in one CSV, a Marketplace column first."""
    from django.http import HttpResponse

    from apps.channels import checkreport

    resp = HttpResponse(checkreport.as_csv_many(checkreport.latest_jobs(), None, request.build_absolute_uri("/")[:-1]),
                        content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="besync-check-all-marketplaces-{timezone.localdate():%Y%m%d}.csv"'
    return resp


def health(request):
    """For outside monitors (HetrixTools): "ok" when BeSync answers and its database works, else HTTP 503.
    No login, no data."""
    from django.db import connection
    from django.http import HttpResponse

    try:
        with connection.cursor() as c:
            c.execute("SELECT 1")
            c.fetchone()
    except Exception:
        return HttpResponse("database down", status=503, content_type="text/plain")
    resp = HttpResponse("ok", content_type="text/plain")
    resp["Cache-Control"] = "no-store"
    return resp


@staff_member_required
def status_besync(request):
    """BeSync's own health for every shop: uptime as HetrixTools sees it, heartbeat gaps, background jobs,
    incidents and maintenance, and the version running."""
    from apps.core import health as hl
    from apps.core.models import Deploy, Incident

    if request.method == "POST" and request.user.is_superuser:
        form = request.POST
        inc = Incident.objects.filter(pk=form.get("pk")).first() if form.get("pk") else Incident()
        if form.get("action") == "delete" and inc.pk:
            inc.delete()
            messages.success(request, "Note deleted.")
            return redirect(reverse("sales:status_besync") + "#incidents")
        inc.kind = form.get("kind") if form.get("kind") in Incident.Kind.values else Incident.Kind.INCIDENT
        inc.state = form.get("state") if form.get("state") in Incident.State.values else Incident.State.INVESTIGATING
        inc.title = form.get("title", "").strip()[:200]
        inc.text = form.get("text", "").strip()[:5000]
        tz = timezone.get_current_timezone()

        def when(name):
            try:
                return timezone.make_aware(datetime.fromisoformat(form.get(name, "")), tz)
            except ValueError:
                return None

        inc.starts_at = when("starts_at") or inc.starts_at or timezone.now()
        inc.ends_at = when("ends_at")
        if inc.state == Incident.State.RESOLVED and not inc.ends_at:
            inc.ends_at = timezone.now()
        if not inc.title:
            messages.error(request, "Give the note a title.")
        else:
            inc.created_by = inc.created_by or request.user
            inc.save()
            messages.success(request, "Note saved: every shop sees it on this tab and on the home page.")
        return redirect(reverse("sales:status_besync") + "#incidents")
    from apps.core.version import NAME, VERSION

    hl.record_deploy()
    period = request.GET.get("period", "month")
    ctx = _status_context()
    edit = Incident.objects.filter(pk=request.GET.get("edit")).first() if request.GET.get("edit") else None
    return render(request, "sales/status_besync.html", {
        "down": ctx["down"], "problems": ctx["problems"], "bad_problems": ctx["bad_problems"],
        "late_jobs": ctx["late_jobs"], "h": hl.history(period), "jobs": hl.jobs(period),
        "incidents": Incident.objects.all()[:30], "edit": edit, "kinds": Incident.Kind.choices,
        "states": Incident.State.choices, "deploys": Deploy.objects.all()[:10], "running": hl.running_commit(),
        "version": f"{NAME} {VERSION}", "now": timezone.localtime(),
        "periods": [("month", "Month"), ("quarter", "Quarter"), ("year", "Year")]})


@staff_member_required
def billing(request):
    """Settings › Billing: what this shop costs to run on BeSync. Today the AI reads; BeSync's own fees and other
    costs come here later."""
    from apps.core import ai_usage
    from apps.core.models import AiUsage, ShopProfile

    shop = ShopProfile.current()
    return render(request, "sales/billing.html", {
        "ai": ai_usage.summary(shop, months=12),
        "recent": AiUsage.objects.filter(shop=shop).select_related("purchase", "user")[:20]})


@staff_member_required
def status_besync_job(request, key):
    """One kind of background job, investigated: failures explained, per marketplace, each failed run."""
    from django.http import Http404

    from apps.core import health as hl

    if key not in {r["key"] for r in hl.jobs("year")} and key not in hl.JOB_LABELS:
        raise Http404
    period = request.GET.get("period", "month")
    ctx = _status_context()
    return render(request, "sales/status_besync_job.html", {
        "down": ctx["down"], "problems": ctx["problems"], "bad_problems": ctx["bad_problems"],
        "late_jobs": ctx["late_jobs"], "d": hl.job_detail(key, period if period in ("month", "quarter", "year") else "month"),
        "periods": [("month", "Month"), ("quarter", "Quarter"), ("year", "Year")]})


@staff_member_required
def home(request):
    """Start page: every menu, today's numbers, the marketplace status and what's new."""
    from django.db.models import DecimalField, ExpressionWrapper, F

    from apps.channels import status as st
    from apps.core.health import banner as health_banner
    from apps.core.news import latest
    from apps.inventory.models import Lot, StockBatch

    S = SalesOrder.Status
    by_status = dict(SalesOrder.objects.filter(archived_at__isnull=True, status__in=[
        S.AWAITING_PAYMENT, S.TO_PICK, S.PACKED]).values_list("status").annotate(n=Count("id")))
    in_stock = StockBatch.objects.filter(quantity_remaining__gt=0)
    money = DecimalField(max_digits=14, decimal_places=4)
    stock = in_stock.aggregate(
        units=Sum("quantity_remaining"), lots=Count("lot", distinct=True),
        cost=Sum(ExpressionWrapper(F("quantity_remaining") * F("unit_cost"), output_field=money)),
        sell=Sum(ExpressionWrapper(F("quantity_remaining") * F("lot__price"), output_field=money)))
    channels = st.channel_statuses()
    shown, _ = st.split_ignored(st.problems(channels, st.timeline()))
    now = timezone.localtime()
    hello = "Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 18 else "Good evening"
    from apps.core.models import ShopProfile

    return render(request, "sales/home.html", {
        "shop": ShopProfile.current(),
        "hello": hello, "now": now, "month": _month_stats(),
        "to_pick": by_status.get(S.TO_PICK, 0), "unpaid": by_status.get(S.AWAITING_PAYMENT, 0),
        "packed": by_status.get(S.PACKED, 0), "stock": stock,
        "today": SalesOrder.objects.filter(ordered_at__date=now.date()).exclude(status=S.CANCELLED).count(),
        "channels": channels, "problems": shown, "bad_problems": sum(1 for p in shown if p.level == "bad"),
        "recent": SalesOrder.objects.select_related("channel").order_by("-ordered_at")[:6],
        "incidents": health_banner(),
        "news": latest(6), "lots_total": Lot.objects.count()})


@staff_member_required
def shop_logo(request):
    """The shop's logo (Settings > My shop). The URL carries ?v=<last change>, so browsers may keep it a year."""
    from django.http import Http404, HttpResponse

    from apps.core.models import ShopProfile

    shop = ShopProfile.current()
    if not shop.logo:
        raise Http404
    resp = HttpResponse(bytes(shop.logo), content_type=shop.logo_type or "image/png")
    resp["Cache-Control"] = "private, max-age=31536000, immutable"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@staff_member_required
def status_trends(request):
    """Per marketplace over a month, quarter or year: home page answer time, API calls per day and the
    differences found by the nightly check, each against the period before."""
    from apps.channels import trends
    from apps.channels.models import Channel
    from apps.channels.status import HIDDEN_KINDS

    period = request.GET.get("period", "month")
    ctx = _status_context()
    return render(request, "sales/status_trends.html", {
        "down": ctx["down"], "problems": ctx["problems"], "bad_problems": ctx["bad_problems"],
        "late_jobs": ctx["late_jobs"], "shop": trends.shop_trends(period),
        "rows": [trends.trends(ch, period) for ch in
                 Channel.objects.exclude(kind__in=HIDDEN_KINDS).exclude(mode=Channel.Mode.PAUSED).order_by("name")],
        "period": period if period in ("month", "quarter", "year") else "month",
        "periods": [("month", "Month"), ("quarter", "Quarter"), ("year", "Year")]})


@staff_member_required
def status_site(request, pk):
    """A year of website checks of one marketplace, shown per month, quarter or year: bars per day or a month
    grid, the outages, and one day check by check."""
    from datetime import date

    from apps.channels import sitecheck
    from apps.channels.models import Channel

    channel = get_object_or_404(Channel, pk=pk)
    try:
        day = date.fromisoformat(request.GET.get("day", ""))
    except ValueError:
        day = timezone.localdate()
    ctx = _status_context()
    return render(request, "sales/status_site.html", {
        "down": ctx["down"], "problems": ctx["problems"], "bad_problems": ctx["bad_problems"],
        "late_jobs": ctx["late_jobs"], "back": "marketplaces", "channel": channel,
        "h": sitecheck.history(channel, day, request.GET.get("period", "month")), "slow_ms": sitecheck.SLOW_MS, "keep_days": sitecheck.KEEP_DAYS,
        "periods": [("month", "Month"), ("quarter", "Quarter"), ("year", "Year")]})


def _section_kinds():
    from apps.inventory.views import _section_kinds as kinds

    from apps.inventory.models import InventorySettings

    inv = InventorySettings.current()
    return [(f, label, kind, choices, getattr(inv, f"part_out_{f}")) for f, label, kind, choices in kinds()]


def _part_out_choices():
    from apps.purchasing import part_out

    return part_out.PRICE_SOURCES, part_out.FALLBACKS
