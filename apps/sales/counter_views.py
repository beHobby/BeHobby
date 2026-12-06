"""Counter Desk screen (see counter.py)."""

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html

from apps.inventory import brickognize
from apps.inventory.models import Lot

from . import counter
from .picking import image_url


@login_required
def counter_desk(request):
    basket = counter.basket_for(request.user)
    q = request.GET.get("q", "").strip()
    if request.method == "POST":
        action = request.POST.get("action", "")
        query = request.GET.urlencode()
        back = reverse("sales:counter") + (f"?{query}" if query and action.startswith("add:") else "")
        if action.startswith("add:"):
            lot = get_object_or_404(Lot, pk=int(action[4:]))
            qty = request.POST.get("qty") or request.POST.get(f"n{lot.pk}") or "1"
            price = None
            try:
                price = Decimal(request.POST.get("price", "").replace(",", ".").replace("€", "").strip())
                price = price.quantize(Decimal("0.01")) if price >= 0 else None
            except InvalidOperation:
                price = None
            counter.add(basket, lot, max(1, int(qty) if qty.isdigit() else 1), price,
                        request.POST.get("comment", "").strip())
            return redirect(back)
        if action.startswith("remove:"):
            basket.lines.filter(pk=int(action[7:])).delete()
        elif action == "empty":
            basket.lines.all().delete()
        for line in basket.lines.all():  # every submit keeps the quantities and prices typed in
            qty, price = request.POST.get(f"q{line.pk}"), request.POST.get(f"p{line.pk}")
            changed = []
            if qty is not None and qty.strip().isdigit():
                if int(qty) == 0:
                    line.delete()
                    continue
                line.quantity, changed = int(qty), changed + ["quantity"]
            if price is not None:
                try:
                    value = Decimal(price.replace(",", ".").replace("€", "").strip())
                    if value >= 0:
                        line.unit_price, changed = value.quantize(Decimal("0.01")), changed + ["unit_price"]
                except InvalidOperation:
                    pass
            if changed:
                line.save(update_fields=changed)
        if action == "create":
            try:
                order = counter.create_order(basket, payment_method=request.POST.get("payment", "cash"),
                                             user=request.user)
            except counter.CounterError as exc:
                messages.error(request, str(exc))
                return redirect("sales:counter")
            messages.success(request, format_html('Order <a href="{}">#{}</a> created: {} paid by {}.',
                                                  reverse("sales:order", args=[order.pk]), order.number,
                                                  f"€{order.grand_total:.2f}", order.payment_method.lower()))
        return redirect("sales:counter")

    lines = list(basket.lines.select_related("lot__item", "lot__color").prefetch_related("lot__locations"))
    from apps.inventory.photos import main_thumbs

    own = main_thumbs([l.lot_id for l in lines])  # the shop's own main picture wins over the catalogue one
    for l in lines:
        l.image = own.get(l.lot_id) or image_url(l.lot.item, l.lot.color_id)
        l.stock = l.lot.quantity
        l.bins = ", ".join(loc.code for loc in l.lot.locations.all())
        l.list_price = counter.counter_price(l.lot)
    f, qs = counter.browse(request.GET)
    page = Paginator(qs.prefetch_related("locations"), counter.TILES_PER_PAGE).get_page(request.GET.get("page"))
    in_basket = {}
    for l in lines:
        in_basket[l.lot_id] = in_basket.get(l.lot_id, 0) + l.quantity
    own = main_thumbs([lot.pk for lot in page])
    for lot in page:
        lot.image = own.get(lot.pk) or image_url(lot.item, lot.color_id)
        lot.bins = ", ".join(loc.code for loc in lot.locations.all())
        lot.counter_price = counter.counter_price(lot)
        lot.in_basket = in_basket.get(lot.pk, 0)
        lot.ink = counter.ink_on(lot.color.rgb)
    from apps.catalog.models import ItemType
    from apps.inventory import browse as stock

    types = stock.type_counts(f)
    keep = request.GET.copy()
    keep.pop("page", None)
    return render(request, "sales/counter.html", {
        "basket": basket, "lines": lines, "totals": counter.totals(lines), "q": q, "f": f, "page": page,
        "keep": keep.urlencode(), "sorts": counter.SORTS,
        "types": [(t.value, t.label, types.get(t.value, 0)) for t in ItemType if types.get(t.value)],
        "colors": stock.color_counts(f), "categories": stock.category_counts(f),
        "auto_add": page.paginator.count == 1 and q.isdigit() and len(q) >= 8,
        "payments": counter.PAYMENT_METHODS, "walk_in": counter.WALK_IN, "pick_up": counter.PICK_UP,
        "short": {l.pk for l, _ in counter.short_lines(lines)},
        "scan_kinds": brickognize.KINDS, "photo_target": reverse("sales:counter"), "photo_counter": True,
    })
