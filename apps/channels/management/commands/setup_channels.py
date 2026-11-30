from decimal import Decimal

from django.core.management.base import BaseCommand

from apps.channels.models import Channel, PricingRule

# Bricqer adds 10% on every channel; we start from the same so prices stay identical.
DEFAULT_MARKUP = Decimal("10")
DEFAULT_ROUNDING = "cent_even"  # Bricqer rounds the markup half-to-even on BrickLink, BrickOwl and behobby.com

DEFAULTS = [
    {"name": "BrickLink", "kind": Channel.Kind.BRICKLINK, "credentials_ref": "BRICKLINK", "daily_call_budget": 4000},
    {"name": "BrickOwl", "kind": Channel.Kind.BRICKOWL, "credentials_ref": "BRICKOWL", "daily_call_budget": None},
    {"name": "behobby.com", "kind": Channel.Kind.WOOCOMMERCE, "credentials_ref": "WOOCOMMERCE",
     "base_url": "https://behobby.com", "daily_call_budget": None},
]


class Command(BaseCommand):
    help = "Create the BrickLink, BrickOwl and behobby.com channels in shadow mode with a 10% markup (existing ones are left alone)."

    def handle(self, *args, **options):
        for d in DEFAULTS:
            channel, created = Channel.objects.get_or_create(name=d["name"], defaults={**d, "mode": Channel.Mode.SHADOW})
            self.stdout.write(f"{'created' if created else 'exists '}  {channel.name} ({channel.kind}, {channel.mode})")
            if not channel.pricing_rules.exists():
                PricingRule.objects.create(channel=channel, name="Markup on lot price", basis=PricingRule.Basis.LOT_PRICE,
                                           adjustment_pct=DEFAULT_MARKUP, rounding=DEFAULT_ROUNDING)
                self.stdout.write(f"         {channel.name}: lot price + {DEFAULT_MARKUP}%, {DEFAULT_ROUNDING}")
