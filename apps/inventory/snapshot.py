"""Daily snapshot: lots, items, units and value in stock (overall and per item type), and that day's sales
(orders, units, revenue, per marketplace) with the month to date."""

from datetime import datetime, time as dtime, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Sum
from django.utils import timezone

from .models import StockBatch, StockSnapshot


def take(day=None) -> StockSnapshot:
    day = day or timezone.localdate()
    money = DecimalField(max_digits=16, decimal_places=4)
    qs = StockBatch.objects.filter(quantity_remaining__gt=0)
    aggs = dict(units=Sum("quantity_remaining"), lots=Count("lot", distinct=True),
                items=Count("lot__item", distinct=True),
                cost=Sum(ExpressionWrapper(F("quantity_remaining") * F("unit_cost"), output_field=money)),
                sell=Sum(ExpressionWrapper(F("quantity_remaining") * F("lot__price"), output_field=money)))
    total = qs.aggregate(**aggs)
    by_type = {r["lot__item__item_type"]: {"lots": r["lots"], "units": r["units"], "sell": float(round(r["sell"] or 0, 2))}
               for r in qs.values("lot__item__item_type").annotate(**aggs)}
    snap, _ = StockSnapshot.objects.update_or_create(day=day, defaults={**_sales(day),
        "lots": total["lots"] or 0, "items": total["items"] or 0, "units": total["units"] or 0,
        "sell_value": round(total["sell"] or Decimal(0), 2), "cost_value": round(total["cost"] or Decimal(0), 2),
        "by_type": by_type})
    return snap


def _sales(day) -> dict:
    from apps.sales.models import OrderLine, SalesOrder

    tz = timezone.get_current_timezone()
    money = DecimalField(max_digits=16, decimal_places=4)
    eur = Sum(ExpressionWrapper(F("unit_price") * F("quantity") * F("order__fx_rate"), output_field=money))
    end = datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=tz)
    month = SalesOrder.objects.filter(ordered_at__gte=datetime.combine(day.replace(day=1), dtime.min, tzinfo=tz),
                                      ordered_at__lt=end).exclude(status=SalesOrder.Status.CANCELLED)
    orders = month.filter(ordered_at__gte=datetime.combine(day, dtime.min, tzinfo=tz))
    lines = OrderLine.objects.filter(order__in=orders)
    day_sales = lines.aggregate(units=Sum("quantity"), eur=eur)
    month_eur = OrderLine.objects.filter(order__in=month).aggregate(eur=eur)["eur"] or Decimal(0)
    by_channel = {}
    for r in lines.values("order__channel__name").annotate(units=Sum("quantity"), eur=eur,
                                                           orders=Count("order", distinct=True)):
        by_channel[r["order__channel__name"] or "?"] = {
            "orders": r["orders"], "units": r["units"] or 0, "revenue": float(round(r["eur"] or 0, 2))}
    return {"orders": orders.count(), "units_sold": day_sales["units"] or 0,
            "revenue": round(day_sales["eur"] or Decimal(0), 2), "month_orders": month.count(),
            "month_revenue": round(month_eur, 2), "revenue_per_day": round(month_eur / day.day, 2),
            "sales_by_channel": by_channel}
