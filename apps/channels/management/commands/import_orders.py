from django.core.management.base import BaseCommand

from apps.channels.adapters import adapter_for
from apps.channels.credentials import MissingCredentials
from apps.channels.http import ChannelUnavailable
from apps.channels.models import Channel
from apps.sales.order_import import import_orders

from ._common import get_channel


class Command(BaseCommand):
    help = "Import new and changed orders from one channel, or from all of them."

    def add_arguments(self, parser):
        parser.add_argument("channel", nargs="?")

    def handle(self, *args, channel=None, **options):
        channels = [get_channel(channel)] if channel else Channel.objects.exclude(mode=Channel.Mode.PAUSED).filter(
            kind__in=[Channel.Kind.BRICKLINK, Channel.Kind.BRICKOWL, Channel.Kind.WOOCOMMERCE]
        )
        for ch in channels:
            try:
                result = import_orders(ch, adapter_for(ch))
            except MissingCredentials as exc:
                self.stdout.write(f"{ch.name}: not connected yet ({exc})")
                continue
            except ChannelUnavailable as exc:
                # One platform down never stops the others.
                self.stderr.write(f"{ch.name} unavailable, will retry next run: {exc}")
                continue
            for line in result.as_lines():
                self.stdout.write(line)
