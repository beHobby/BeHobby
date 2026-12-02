"""Inventory menu: browse lots, open one to change price, location or quantity, and add stock from BrickStore."""

from datetime import date
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.db.models import Count, F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render

from apps.bricqer.importer import _split_locations
from apps.catalog.models import ItemType
from apps.purchasing.brickstore import BrickStoreError, draft_purchase_from_bsx, parse_bsx
from apps.purchasing.models import Purchase, Supplier
from apps.purchasing.posting import PostingError, allocate_by_price, post_purchase
from apps.sales.picking import image_url

from . import browse
from .models import Lot, LotLocation, StockMovement
from .services import InsufficientStock, set_locations, set_lot_quantity, update_lot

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


def _drafts() -> int:
    return Purchase.objects.filter(status=Purchase.Status.DRAFT).count()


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
    for lot in rows:
        lot.image = image_url(lot.item, lot.color_id)
        lot.codes = locs.get(lot.pk, [])
        lot.avg_cost = lot.cost_value / lot.qty if lot.qty and lot.cost_value is not None else None
        lot.margin = (lot.price / Decimal("1.21") - lot.avg_cost) / (lot.price / Decimal("1.21")) * 100 \
            if lot.avg_cost is not None and lot.price else None
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "inventory/list.html", {
        "f": f, "page": page, "rows": rows, "totals": browse.totals(qs),
        "types": ItemType.choices, "stocks": browse.STOCK_FILTERS, "sorts": browse.SORTS,
        "query": params.urlencode(), "drafts": _drafts(),
    })


@staff_member_required
def lot_detail(request, pk):
    lot = get_object_or_404(Lot.objects.select_related("item", "color"), pk=pk)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "save":
                changed = update_lot(
                    lot, price=_money(request.POST.get("price")) or lot.price, user=request.user,
                    comments=request.POST.get("comments", "").strip()[:500],
                    remarks=request.POST.get("remarks", "").strip()[:500],
                    is_listed=request.POST.get("is_listed") == "1",
                    price_locked=request.POST.get("price_locked") == "1",
                )
                moved = set_locations(lot, _split_locations(request.POST.get("locations", "")), user=request.user)
                if changed:
                    _queue(lot)
                messages.success(request, "Saved." if changed or moved else "Nothing changed.")
            elif action == "quantity":
                value = int(request.POST.get("quantity", ""))
                reason = request.POST.get("reason", "").strip()[:300] or "Counted"
                change = set_lot_quantity(lot, value, kind=StockMovement.Kind.CORRECTION, reference="inventory",
                                          user=request.user, reason=reason)
                if change:
                    _queue(lot)
                messages.success(request, f"Quantity {change:+d}, now {lot.quantity}." if change else "Quantity unchanged.")
        except ValueError as exc:
            messages.warning(request, str(exc) if "invalid literal" not in str(exc) else "Enter a whole number.")
        except InsufficientStock as exc:
            messages.warning(request, str(exc))
        return redirect("inventory:lot", pk=lot.pk)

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
    return render(request, "inventory/lot.html", {
        "lot": lot, "image": image_url(lot.item, lot.color_id), "batches": batches, "quantity": quantity,
        "avg_cost": avg_cost, "cost_value": cost_value, "ordered": ordered, "sell_value": quantity * lot.price,
        "drafts": _drafts(),
        "net_price": lot.price / Decimal("1.21"),
        "margin": (lot.price / Decimal("1.21") - avg_cost) / (lot.price / Decimal("1.21")) * 100
        if avg_cost is not None and lot.price else None,
        "locations": ", ".join(ll.location.code for ll in LotLocation.objects.filter(lot=lot)
                               .select_related("location").order_by("-is_primary", "location__code")),
        "movements": lot.movements.select_related("from_location", "to_location", "user").order_by("-at", "-id")[:40],
        "listings": lot.listings.select_related("channel").order_by("channel__name"),
        "prices": lot.price_history.all()[:10],
    })


class AddStockForm(forms.Form):
    file = forms.FileField(label="BrickStore file (.bsx)")
    supplier = forms.CharField(max_length=200, required=False)
    purchase_date = forms.DateField(required=False, initial=date.today, widget=forms.DateInput(attrs={"type": "date"}))
    description = forms.CharField(max_length=300, required=False)
    invoice_total = forms.DecimalField(required=False, max_digits=14, decimal_places=2, min_value=0)


@staff_member_required
def add_stock(request):
    form = AddStockForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            rows = parse_bsx(form.cleaned_data["file"].read())
            purchase = draft_purchase_from_bsx(
                rows, supplier_name=form.cleaned_data["supplier"] or "",
                purchase_date=form.cleaned_data["purchase_date"],
                description=form.cleaned_data["description"] or form.cleaned_data["file"].name,
                invoice_total=form.cleaned_data["invoice_total"],
            )
        except BrickStoreError as exc:
            form.add_error("file", str(exc))
        else:
            units = sum(r.quantity for r in rows)
            messages.success(request, f"Draft purchase #{purchase.number}: {len(rows)} lines, {units:,} pieces. "
                                      "Check it, then put it in stock.")
            return redirect("inventory:purchase", pk=purchase.pk)
    return render(request, "inventory/add.html", {
        "form": form, "suppliers": Supplier.objects.values_list("name", flat=True), "drafts": _drafts(),
        "draft_list": Purchase.objects.filter(status=Purchase.Status.DRAFT).annotate(
            n=Count("lines"), units=Sum("lines__quantity")).order_by("-number"),
    })


PURCHASE_TABS = [("draft", "Drafts"), ("posted", "In stock"), ("imported", "From Bricqer"), ("all", "All")]


@staff_member_required
def purchases(request):
    tab = request.GET.get("tab") if request.GET.get("tab") in dict(PURCHASE_TABS) else "draft"
    q = request.GET.get("q", "").strip()
    qs = Purchase.objects.select_related("supplier").annotate(n=Count("lines"), units=Sum("lines__quantity"))
    if tab != "all":
        qs = qs.filter(status=tab)
    if q:
        cond = Q(description__icontains=q) | Q(supplier__name__icontains=q)
        if q.lstrip("#").isdigit():
            cond |= Q(number=int(q.lstrip("#"))) | Q(bricqer_purchase_no=int(q.lstrip("#")))
        qs = qs.filter(cond)
    counts = dict(Purchase.objects.values_list("status").annotate(n=Count("id")))
    page = Paginator(qs.order_by("-number"), PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "inventory/purchases.html", {
        "page": page, "tab": tab, "tabs": [(k, label, counts.get(k) if k != "all" else sum(counts.values()))
                                            for k, label in PURCHASE_TABS], "q": q, "drafts": counts.get("draft", 0)})


def _line_rows(purchase):
    """The purchase lines, each with the lot it goes into: its batch's lot once posted, else the lot posting
    would add it to (same item, colour, condition, completeness), or None for a new lot."""
    lines = list(purchase.lines.select_related("item", "color", "stock_batch__lot").order_by("receipt_no", "id"))
    keys = {(l.item_id, l.color_id, l.condition, l.completeness) for l in lines}
    existing = {}
    if keys and purchase.status == Purchase.Status.DRAFT:
        candidates = (Lot.objects.filter(item_id__in={k[0] for k in keys}, status=Lot.Status.ACTIVE)
                      .annotate(qty=Sum("batches__quantity_remaining")).order_by("id"))
        for lot in candidates:
            existing.setdefault((lot.item_id, lot.color_id, lot.condition, lot.completeness), lot)
    for line in lines:
        line.image = image_url(line.item, line.color_id)
        batch = getattr(line, "stock_batch", None)
        line.lot = batch.lot if batch else existing.get((line.item_id, line.color_id, line.condition, line.completeness))
    return lines


@staff_member_required
def purchase_detail(request, pk):
    purchase = get_object_or_404(Purchase.objects.select_related("supplier"), pk=pk)
    is_draft = purchase.status == Purchase.Status.DRAFT
    if request.method == "POST":
        if not is_draft:
            messages.warning(request, "Only a draft can be changed.")
            return redirect("inventory:purchase", pk=pk)
        action = request.POST.get("action")
        if action == "delete":
            number = purchase.number
            purchase.delete()
            messages.success(request, f"Draft purchase #{number} deleted. Nothing was in stock yet.")
            return redirect("inventory:add")
        try:
            _save_draft(purchase, request.POST)
            if action == "spread":
                allocate_by_price(purchase)
                messages.success(request, "Invoice total spread over the lines by selling price.")
            elif action == "post":
                lots = post_purchase(purchase, user=request.user)
                units = purchase.lines.filter(included=True).aggregate(n=Sum("quantity"))["n"] or 0
                messages.success(request, f"Purchase #{purchase.number} is in stock: {units:,} pieces in {len(lots)} lots.")
            else:
                messages.success(request, "Saved.")
        except (ValueError, PostingError) as exc:
            messages.warning(request, str(exc))
        return redirect("inventory:purchase", pk=pk)

    lines = _line_rows(purchase)
    included = [l for l in lines if l.included]
    total_cost = sum((l.unit_cost * l.quantity for l in included if l.unit_cost is not None), Decimal(0))
    sell = sum(((l.sell_price if l.sell_price is not None else (l.lot.price if l.lot else 0)) * l.quantity
                for l in included), Decimal(0))
    return render(request, "inventory/purchase.html", {
        "purchase": purchase, "is_draft": is_draft, "lines": lines,
        "units": sum(l.quantity for l in included), "total_cost": total_cost, "sell_value": sell,
        "new_lots": sum(1 for l in included if l.lot is None),
        "no_cost": sum(1 for l in included if l.unit_cost is None),
        "no_price": sum(1 for l in included if l.lot is None and l.sell_price is None),
        "difference": (purchase.invoice_total - total_cost) if purchase.invoice_total is not None else None,
        "suppliers": Supplier.objects.values_list("name", flat=True), "drafts": _drafts(),
    })


def _save_draft(purchase: Purchase, data) -> None:
    supplier = data.get("supplier", "").strip()
    purchase.supplier = Supplier.objects.get_or_create(name=supplier)[0] if supplier else None
    purchase.description = data.get("description", "").strip()[:300]
    purchase.purchase_date = date.fromisoformat(data["purchase_date"]) if data.get("purchase_date") else None
    purchase.invoice_total = _money(data.get("invoice_total"))
    purchase.save()
    by_id = {l.pk: l for l in purchase.lines.all()}
    for raw in data.getlist("line"):
        line = by_id.get(int(raw)) if raw.isdigit() else None
        if line is None:
            continue
        new = {
            "unit_cost": _money(data.get(f"c{line.pk}")),
            "sell_price": _money(data.get(f"p{line.pk}")),
            "location_code": data.get(f"l{line.pk}", "").strip()[:100],
            "included": data.get(f"i{line.pk}") == "1",
        }
        if any(getattr(line, k) != v for k, v in new.items()):
            for k, v in new.items():
                setattr(line, k, v)
            line.save(update_fields=list(new) + ["updated_at"])

