"""The one VAT rate BeSync uses to go from a price incl. VAT to excl. VAT.

Prices (lot prices, order lines) are stored incl. VAT, as the buyer pays them; costs and profit are
always excl. VAT. BeHobby is not OSS-registered, so every sale carries Belgian VAT (21%): change
SHOP_VAT_RATE in the settings (or the environment) if that ever changes.
"""

from decimal import Decimal

from django.conf import settings


def rate() -> Decimal:
    """21 -> Decimal('21')."""
    return Decimal(str(getattr(settings, "SHOP_VAT_RATE", "21")))


def factor() -> Decimal:
    """21% -> 1.21."""
    return 1 + rate() / 100


def excl_vat(price) -> Decimal | None:
    """A price incl. VAT -> the same price excl. VAT (not rounded): 125.99 -> 104.124..."""
    if price is None or price == "":
        return None
    return Decimal(price) / factor()


# --- Per country (Settings › VAT) -------------------------------------------------------------------------------

OSS_THRESHOLD = Decimal(10000)  # EU-wide yearly limit for distance sales to consumers in other EU countries


def home_country() -> str:
    from .models import ShopProfile

    return (ShopProfile.current().country or "BE").upper()


def rate_for(country_code: str, postal_code: str = "") -> Decimal:
    """The VAT % a buyer in this country pays: the country's rate from Settings › VAT, else the shop's own.
    Postcodes outside the EU VAT area (Canary Islands, French overseas...) pay none."""
    from .models import Country

    c = Country.objects.filter(code=(country_code or "").upper()).first()
    if c is None:
        return rate()
    if c.is_eu and not c.in_eu_vat_area(postal_code):
        return Decimal(0)
    return rate() if c.vat_rate is None else Decimal(c.vat_rate)


def update_rates(oss: bool) -> int:
    """Settings › VAT "Update tax rates": registered for OSS -> every EU country gets its own standard rate;
    not registered -> every EU country gets the shop's rate. Countries outside the EU: 0%. Returns how many
    countries changed."""
    from .models import Country

    home, own = home_country(), rate()
    changed = 0
    for c in Country.objects.all():
        if c.is_eu:
            new = Decimal(c.standard_vat_rate) if (oss or c.code == home) and c.standard_vat_rate else own
        else:
            new = Decimal(0)
        if c.vat_rate is None or Decimal(c.vat_rate) != new:
            c.vat_rate = new
            c.save(update_fields=["vat_rate"])
            changed += 1
    return changed


def oss_sales(year: int | None = None) -> dict:
    """Sales this calendar year (excl. VAT) to buyers in other EU countries: what counts towards the €10,000
    One-Stop Shop limit. Cancelled orders don't count. Business buyers with a VAT number would not count either,
    but orders don't say so yet, so this is on the safe side."""
    from django.utils import timezone

    from apps.sales.models import SalesOrder

    from .models import Country

    year = year or timezone.localdate().year
    home = home_country()
    eu = set(Country.objects.filter(is_eu=True).exclude(code=home).values_list("code", flat=True))
    orders = (SalesOrder.objects.filter(ordered_at__year=year).exclude(status=SalesOrder.Status.CANCELLED)
              .select_related("shipping_address", "billing_address"))
    by_country, total = {}, Decimal(0)
    for o in orders.iterator():
        a = o.shipping_address or o.billing_address
        if a is None or a.country_id not in eu or not a.country.in_eu_vat_area(a.postal_code):
            continue
        net = Decimal(o.grand_total or 0) - Decimal(o.vat_amount or 0) if o.vat_amount else \
            Decimal(o.grand_total or 0) / factor()
        by_country[a.country_id] = by_country.get(a.country_id, Decimal(0)) + net
        total += net
    return {"year": year, "total": total.quantize(Decimal("0.01")), "threshold": OSS_THRESHOLD,
            "pct": float(total / OSS_THRESHOLD * 100),
            "by_country": sorted(((k, v.quantize(Decimal("0.01"))) for k, v in by_country.items() if v > 0),
                                 key=lambda kv: -kv[1])}
