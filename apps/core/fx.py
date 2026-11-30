"""Exchange rates from the European Central Bank, stored per day in FxRate.

The ECB publishes how many units of each currency one euro buys; we store the inverse
(EUR for one unit), so an amount in USD times rate_to_eur gives EUR.
"""

import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal

import requests

from .models import FxRate
from .version import USER_AGENT

DAILY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
LAST_90_DAYS_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
QUANT = Decimal("0.00000001")


def parse_ecb(xml_text: str) -> list[tuple[date, str, Decimal]]:
    rows = []
    for day in ET.fromstring(xml_text).iter():
        if day.tag.endswith("Cube") and "time" in day.attrib:
            on = date.fromisoformat(day.attrib["time"])
            for cube in day:
                rate = Decimal(cube.attrib["rate"])
                rows.append((on, cube.attrib["currency"], (Decimal(1) / rate).quantize(QUANT)))
    return rows


def store_rates(rows) -> int:
    created = 0
    for on, currency, rate in rows:
        _, was_created = FxRate.objects.update_or_create(
            date=on, currency=currency, defaults={"rate_to_eur": rate, "source": "ecb"}
        )
        created += was_created
    return created


def fetch_ecb(last_90_days: bool = False, session=None) -> int:
    session = session or requests
    response = session.get(LAST_90_DAYS_URL if last_90_days else DAILY_URL, headers={"User-Agent": USER_AGENT},
                           timeout=30)
    response.raise_for_status()
    return store_rates(parse_ecb(response.text))


def rate_on(currency: str, on: date) -> Decimal | None:
    """EUR per unit on that day, or the last published rate before it (weekends, holidays)."""
    if currency == "EUR":
        return Decimal(1)
    row = FxRate.objects.filter(currency=currency, date__lte=on).order_by("-date").first()
    return row.rate_to_eur if row else None
