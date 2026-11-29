from decimal import Decimal

from django.core.management.base import BaseCommand

from apps.channels.models import PricingRule
from apps.channels.pricing import ROUNDING

from ._common import get_channel


class Command(BaseCommand):
    help = "Set a channel's markup on the lot price, e.g. set_markup BrickLink 10 --rounding 3dp"

    def add_arguments(self, parser):
        parser.add_argument("channel")
        parser.add_argument("percent", type=Decimal)
        parser.add_argument("--rounding", choices=sorted(ROUNDING), default="none")

    def handle(self, *args, channel, percent, rounding, **options):
        ch = get_channel(channel)
        rule, _ = PricingRule.objects.update_or_create(
            channel=ch, basis=PricingRule.Basis.LOT_PRICE, position=0,
            defaults={"name": "Markup on lot price", "adjustment_pct": percent, "rounding": rounding, "is_active": True},
        )
        self.stdout.write(f"{ch.name}: lot price + {rule.adjustment_pct}%, rounding {rule.rounding}")
