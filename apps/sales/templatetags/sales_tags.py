from django import template

register = template.Library()


@register.filter
def get_item(mapping, key):
    return mapping.get(key, [])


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
