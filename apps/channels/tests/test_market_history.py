from datetime import datetime, timezone
from decimal import Decimal

from apps.channels import market
from apps.channels.models import MarketSale, MarketSnapshot


def sale(day, qty=1, price="0.10", seller="BE", buyer="FR"):
    return {"date_ordered": f"{day}T10:00:00.000Z", "quantity": qty, "unit_price": price,
            "seller_country_code": seller, "buyer_country_code": buyer}


def sold(*sales):
    return {"unit_quantity": len(sales), "total_quantity": sum(s["quantity"] for s in sales),
            "avg_price": "0.10", "qty_avg_price": "0.10", "min_price": "0.05", "max_price": "0.20",
            "price_detail": list(sales)}


def test_sales_are_merged_and_kept_beyond_six_months(stock):
    part = stock["part"]
    june = datetime(2026, 12, 2, tzinfo=timezone.utc)
    market.record_history(part.item, part.color_id, "U", "sold", "eu",
                          sold(sale("2026-06-10"), sale("2026-09-01", 5), sale("2026-11-30")), june)
    # three months later BrickLink no longer shows June, and lists a new sale; September and November again
    later = datetime(2027, 3, 1, tzinfo=timezone.utc)
    market.record_history(part.item, part.color_id, "U", "sold", "eu",
                          sold(sale("2026-09-01", 5), sale("2026-11-30"), sale("2027-02-14", 3, "0.12")), later)
    rows = list(MarketSale.objects.order_by("ordered_at").values_list("ordered_at__date", "quantity"))
    assert [(d.isoformat(), q) for d, q in rows] == [("2026-06-10", 1), ("2026-09-01", 5), ("2026-11-30", 1),
                                                    ("2027-02-14", 3)]
    s = MarketSale.objects.get(quantity=3)
    assert (s.unit_price, s.seller_country, s.buyer_country, s.market) == (Decimal("0.12"), "BE", "FR", "eu")
    # one snapshot per day and kind
    assert MarketSnapshot.objects.filter(kind="sold").count() == 2
    market.record_history(part.item, part.color_id, "U", "sold", "eu", sold(sale("2027-02-14", 3)), later)
    assert MarketSnapshot.objects.filter(kind="sold").count() == 2
    months = market.stored_monthly_sales(part.item, part.color_id, "U", "eu", "2026-06")
    assert [m["month"] for m in months][0] == "2026-06"


def test_stock_snapshot_without_sales(stock):
    item = stock["set"].item
    market.record_history(item, 0, "U", "stock", "", {"unit_quantity": 40, "total_quantity": 90, "min_price": "300"})
    snap = MarketSnapshot.objects.get()
    assert (snap.kind, snap.lots, snap.quantity, snap.min_price) == ("stock", 40, 90, Decimal("300"))
    assert not MarketSale.objects.exists()
