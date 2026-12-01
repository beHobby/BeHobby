from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import picker, picking
from .models import PickSession, SalesOrder, Shipment


@staff_member_required
def orders(request):
    if request.method == "POST":
        session = picker.start(request.POST.getlist("order"), request.user)
        if session is None:
            messages.warning(request, "Choose at least one paid order with something left to pick.")
            return redirect("sales:orders")
        return redirect("sales:pick", pk=session.pk)
    groups = picker.order_groups()
    open_picks = PickSession.objects.filter(finished_at=None).order_by("-started_at")[:5]
    return render(request, "sales/orders.html", {"groups": groups, "open_picks": open_picks})


@staff_member_required
def pick(request, pk):
    session = get_object_or_404(PickSession, pk=pk)
    all_steps = picker.steps(session)
    step = picker.current(session, all_steps)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "finish":
            picker.finish(session)
            return redirect("sales:orders")
        if step is not None and str(step.lot.pk) == request.POST.get("lot"):
            if action == "skip":
                picker.skip(session, step)
            else:
                picker.confirm(session, step, {
                    row.line.pk: request.POST.get(f"q{row.line.pk}", 0) for row in step.rows})
        return redirect("sales:pick", pk=session.pk)
    cards = [(o, letter, colour, picker._card(o)) for o, letter, colour in picker.session_orders(session)]
    return render(request, "sales/pick.html", {
        "session": session, "step": step, "steps": all_steps, "cards": cards,
        "position": next((i for i, s in enumerate(all_steps, 1) if s is step), len(all_steps)),
    })


@staff_member_required
def pick_print(request, pk):
    session = get_object_or_404(PickSession, pk=pk)
    orders = picking.orders_for(session.orders.values_list("pk", flat=True))
    lines = picking.pick_list(orders)
    return render(request, "sales/pick_list.html", {
        "orders": orders, "lines": lines, "total_qty": sum(l.quantity for l in lines), "now": timezone.now()})


@staff_member_required
def order(request, pk):
    order = get_object_or_404(SalesOrder.objects.select_related(
        "channel", "customer", "shipping_address__country", "pickup_point_address__country"), pk=pk)
    lines = order.lines.select_related("lot__item", "lot__color").order_by("id")
    bins = picking.bins_for({l.lot_id for l in lines if l.lot_id})
    rows = [(l, picking._describe(l, bins)) for l in lines]
    return render(request, "sales/order.html", {
        "order": order, "rows": rows, "card": picker._card(order), "shipments": order.shipments.all(),
        "S": SalesOrder.Status,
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
        messages.warning(request, "Nothing left to pick, or the order isn't paid.")
    elif action == "paid":
        if order.status == SalesOrder.Status.AWAITING_PAYMENT:
            order.status = SalesOrder.Status.TO_PICK
            order.paid_at = order.paid_at or timezone.now()
            order.save(update_fields=["status", "paid_at", "updated_at"])
            messages.success(request, f"Order #{order.number} marked as paid.")
    elif action == "pack":
        if picking.mark_packed([order]):
            messages.success(request, f"Order #{order.number} packed.")
    elif action == "ship":
        weight = request.POST.get("weight_g") or None
        if picking.mark_shipped([order], tracking_number=request.POST.get("tracking", "").strip(),
                                carrier=request.POST.get("carrier", "").strip()):
            if weight:
                Shipment.objects.filter(order=order).order_by("-id").update(weight_g=int(weight))
            messages.success(request, f"Order #{order.number} shipped.")
    elif action == "unpick":
        picker.unpick(order)
        messages.success(request, f"Order #{order.number} set back to nothing picked.")
    return redirect("sales:order", pk=order.pk)


@staff_member_required
def packing_list(request, pk):
    orders = picking.orders_for([pk])
    return render(request, "sales/packing_list.html", {"pages": picking.packing_lists(orders)})
