from django.core.management.base import BaseCommand

from apps.channels.models import Channel, PricingRule

# No markup per channel: the lot price is what every platform shows (Yves, 2 Dec 2026).
# Settings > Marketplace pricing sets a % per channel, like Bricqer (100% = the lot price).

DEFAULTS = [
    {"name": "BrickLink", "kind": Channel.Kind.BRICKLINK, "credentials_ref": "BRICKLINK", "daily_call_budget": 4000},
    {"name": "BrickOwl", "kind": Channel.Kind.BRICKOWL, "credentials_ref": "BRICKOWL", "daily_call_budget": None},
    {"name": "behobby.com", "kind": Channel.Kind.WOOCOMMERCE, "credentials_ref": "WOOCOMMERCE",
     "base_url": "https://behobby.com", "daily_call_budget": None},
]


class Command(BaseCommand):
    help = "Create the BrickLink, BrickOwl and behobby.com channels in shadow mode (existing ones are left alone)."

    def handle(self, *args, **options):
        for d in DEFAULTS:
            channel, created = Channel.objects.get_or_create(name=d["name"], defaults={**d, "mode": Channel.Mode.SHADOW})
            self.stdout.write(f"{'created' if created else 'exists '}  {channel.name} ({channel.kind}, {channel.mode})")
            if not channel.pricing_rules.exists():  # 100%: set another % in Settings > Marketplace pricing
                PricingRule.objects.create(channel=channel, name="Marketplace pricing", basis=PricingRule.Basis.LOT_PRICE,
                                           adjustment_pct=0, rounding="cent_even")
