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
        parser.add_argument("--full", action="store_true",
                            help="Ignore where the last run stopped and read every order the platform returns")

    def handle(self, *args, channel=None, full=False, **options):
        channels = [get_channel(channel)] if channel else Channel.objects.exclude(mode=Channel.Mode.PAUSED).filter(
            kind__in=[Channel.Kind.BRICKLINK, Channel.Kind.BRICKOWL, Channel.Kind.WOOCOMMERCE]
        )
        for ch in channels:
            if full:
                ch.order_cursor = ""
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
            if ch.kind == Channel.Kind.BRICKLINK:
                from apps.sales import feedback

                checked = feedback.refresh_recent(ch)
                if checked:
                    self.stdout.write(f"{ch.name}: buyer feedback checked for {checked} customer{'s' if checked != 1 else ''}")
