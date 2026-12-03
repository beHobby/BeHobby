"""Template helpers for translation, loaded in every template (settings.TEMPLATES builtins)."""

from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def count_of(value):
    """A number for {% blocktranslate count %}: the length of a list, else the value as a number."""
    if isinstance(value, (int, float, Decimal)):
        return value
    if hasattr(value, "__len__") and not isinstance(value, str):
        return len(value)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return 0
