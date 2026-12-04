from django.core.management.base import BaseCommand

from apps.channels.adapters import adapter_for
from apps.channels.credentials import MissingCredentials
from apps.channels.http import ChannelUnavailable
from apps.channels.models import Channel
from apps.sales.order_import import import_history

from ._common import get_channel


class Command(BaseCommand):
    help = ("Import the orders from before BeSync (finished and filed ones too) from one marketplace or all, "
            "oldest first, at most --max per marketplace per run. They never take stock and land in Orders › Archive. "
            "Run it again until nothing is left (BrickLink: 2 calls per order).")

    def add_arguments(self, parser):
        parser.add_argument("channel", nargs="?")
        parser.add_argument("--max", type=int, default=400, help="Orders per marketplace in this run (default 400)")

    def handle(self, *args, channel=None, max=400, **options):
        channels = [get_channel(channel)] if channel else Channel.objects.exclude(mode=Channel.Mode.PAUSED).filter(
            kind__in=[Channel.Kind.BRICKLINK, Channel.Kind.BRICKOWL, Channel.Kind.WOOCOMMERCE])
        for ch in channels:
            try:
                result = import_history(ch, adapter_for(ch), limit=max)
            except MissingCredentials as exc:
                self.stdout.write(f"{ch.name}: not connected yet ({exc})")
                continue
            except ChannelUnavailable as exc:
                self.stderr.write(f"{ch.name} unavailable, try again later: {exc}")
                continue
            for line in result.as_lines():
                self.stdout.write(line)
