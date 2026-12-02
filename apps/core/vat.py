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
