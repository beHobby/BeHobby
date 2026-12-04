from django import template

register = template.Library()


@register.filter
def get_item(mapping, key):
    return mapping.get(key, [])


CONDITIONS = {"N": "New", "U": "Used", "NEW": "N", "USED": "U"}


@register.filter
def cond(value):
    """The condition pictogram used everywhere in BeSync: green N (new), outlined U (used).
    Takes N/U or New/Used."""
    from django.utils.html import format_html

    code = str(value or "").strip().upper()
    code = CONDITIONS.get(code, code) if len(code) > 1 else code
    if code not in ("N", "U"):
        return ""
    return format_html('<span class="cond {}" title="{}">{}</span>', code, CONDITIONS[code], code)


SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}


@register.filter
def money(value, currency="EUR"):
    """An amount always with its currency: €12.50, $3.00, 12.50 CHF."""
    from decimal import Decimal, InvalidOperation

    from django.utils.formats import number_format

    try:
        amount = Decimal(str(value if value not in (None, "") else 0))
    except InvalidOperation:
        return value
    currency = (currency or "EUR").upper()
    sign, amount = ("−", -amount) if amount < 0 else ("", amount)
    text = number_format(amount.quantize(Decimal("0.01")), 2)
    return f"{sign}{SYMBOLS[currency]}{text}" if currency in SYMBOLS else f"{sign}{text} {currency}"


@register.filter
def unit_money(value, currency="EUR"):
    """A cost per piece with its currency, up to 4 decimals: €0.0412, €12.50, 0.031 CHF."""
    from decimal import Decimal, InvalidOperation

    from django.utils.formats import number_format

    if value in (None, ""):
        return "–"
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.0001"))
    except InvalidOperation:
        return value
    currency = (currency or "EUR").upper()
    sign, amount = ("−", -amount) if amount < 0 else ("", amount)
    places = max(2, len(f"{amount:.4f}".rstrip("0").split(".")[1]))
    text = number_format(amount, places)
    return f"{sign}{SYMBOLS[currency]}{text}" if currency in SYMBOLS else f"{sign}{text} {currency}"


@register.filter
def vat_label(order):
    """incl. VAT or excl. VAT for an order's amounts: buyers outside the EU and EU businesses (reverse charge)
    pay no VAT."""
    from django.utils.html import format_html

    excl = getattr(order, "vat_treatment", "") in ("eu_reverse_charge", "outside_eu")
    return format_html('<span class="vat">{}</span>', "excl. VAT" if excl else "incl. VAT")


MARKS = {"bricklink": "BL", "brickowl": "BO", "woocommerce": "W"}


@register.filter
def mk_label(kind):
    return MARKS.get(kind, (kind or "?")[:2].upper())


@register.filter
def mk_class(kind):
    return kind if kind in MARKS else "other"


@register.filter
def ago(value):
    """'today 14:05', 'yesterday', weekday within a week, else 03/11."""
    from django.utils import timezone

    if not value:
        return ""
    local = timezone.localtime(value)
    days = (timezone.localdate() - local.date()).days
    if days <= 0:
        return f"today {local:%H:%M}"
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"{days} days ago"
    return f"{local:%d/%m}"


@register.filter
def is_dark(rgb):
    """True when white text reads better on this colour (hex like '05131D')."""
    try:
        r, g, b = (int(str(rgb)[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return False
    return (0.299 * r + 0.587 * g + 0.114 * b) < 140


# Carrier badges: brand colours with the carrier's name, matched on the shipping method text.
# (key, words to look for, label, background, text colour)
CARRIERS = [
    ("mondialrelay", ("mondial relay", "mondialrelay", "mondial-relay"), "Mondial Relay", "#96154a", "#ffffff"),
    ("bpost", ("bpost", "b-post", "belgian post", "bpack"), "bpost", "#ef2637", "#ffffff"),
    ("postnl", ("postnl", "post nl"), "PostNL", "#ff6200", "#ffffff"),
    ("dhl", ("dhl",), "DHL", "#ffcc00", "#d40511"),
    ("dpd", ("dpd",), "DPD", "#dc0032", "#ffffff"),
    ("gls", ("gls",), "GLS", "#061ab1", "#ffd100"),
    ("ups", ("ups",), "UPS", "#351c15", "#ffb500"),
    ("fedex", ("fedex",), "FedEx", "#4d148c", "#ff6600"),
    ("colissimo", ("colissimo", "la poste"), "Colissimo", "#ffcd00", "#003da5"),
    ("royalmail", ("royal mail",), "Royal Mail", "#da202a", "#ffe000"),
    ("deutschepost", ("deutsche post",), "Deutsche Post", "#ffcc00", "#000000"),
    ("sendcloud", ("sendcloud",), "Sendcloud", "#0a2540", "#ffffff"),
]


def carrier_of(method: str):
    import re

    m = (method or "").lower()
    for key, words, label, bg, fg in CARRIERS:
        if any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", m) for w in words):
            return key, label, bg, fg
    return None


@register.simple_tag
def carrier_badge(order, detail=True):
    """The carrier as a coloured badge, plus how it's delivered (pick-up point / home). Full method on hover."""
    from django.utils.html import format_html

    method = order.shipping_method or ""
    if not method:
        return format_html('<span class="carrier none">No shipping method</span>')
    found = carrier_of(method)
    low = method.lower()
    kind = ("🤝 Collect" if "local" in low or "afhalen" in low or "retrait" in low
            else "📍 Pick-up point" if order.is_pickup else "🏠 Home")
    badge = (format_html('<span class="cbadge" style="background:{};color:{}">{}</span>', found[2], found[3], found[1])
             if found else format_html('<span class="cbadge other">{}</span>', method[:40]))
    if not detail or not found:
        return format_html('<span class="carrier" title="{}">{}</span>', method, badge)
    return format_html('<span class="carrier" title="{}">{} <span class="ckind">{}</span></span>', method, badge, kind)


@register.filter
def amount(value):
    """An amount for an input box without trailing zeros: 0.0800 -> 0.08, 0.1250 -> 0.125, 85 -> 85.00."""
    if value is None or value == "":
        return ""
    text = f"{value:.4f}".rstrip("0")
    return text + "0" * (2 - len(text.split(".")[1]))


@register.filter
def excl_vat(value):
    """A price incl. VAT -> excl. VAT (apps.core.vat), for showing both: {{ lot.price|excl_vat|floatformat:2 }}."""
    from apps.core.vat import excl_vat as convert

    return convert(value)


@register.simple_tag
def vat_rate():
    """The shop's VAT rate in %, e.g. 21."""
    from apps.core.vat import rate

    return f"{rate().normalize():f}"


@register.simple_tag
def status_problems():
    """Red problems for the Status menu item (marketplace offline, changes that could not be sent)."""
    from apps.channels.status import problem_count

    try:
        return problem_count()
    except Exception:  # never break a page for a badge
        return 0


@register.simple_tag
def shop_profile():
    """The shop's name, logo and contacts (Settings > My shop)."""
    from apps.core.models import ShopProfile

    return ShopProfile.current()


@register.simple_tag
def besync_badge():
    """The badge on the Status › BeSync tab (down, incident, maintenance, failed runs), or None."""
    from apps.core.health import badge

    return badge()
