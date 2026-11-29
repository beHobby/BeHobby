from django.core.management.base import BaseCommand

from apps.channels.adapters import adapter_for
from apps.channels.models import Channel
from apps.channels.outbox import process_outbox

from ._common import get_channel


class Command(BaseCommand):
    help = "Send queued stock and price changes. In shadow mode they are only logged."

    def add_arguments(self, parser):
        parser.add_argument("channel", nargs="?")
        parser.add_argument("--limit", type=int, default=500)

    def handle(self, *args, channel=None, limit=500, **options):
        channels = [get_channel(channel)] if channel else Channel.objects.filter(
            kind__in=[Channel.Kind.BRICKLINK, Channel.Kind.BRICKOWL, Channel.Kind.WOOCOMMERCE]
        )
        for ch in channels:
            adapter = adapter_for(ch) if ch.mode == Channel.Mode.LIVE else None
            r = process_outbox(ch, adapter, limit=limit)
            self.stdout.write(
                f"{ch.name} ({ch.mode}): sent {r.sent}, logged only {r.skipped_shadow}, failed {r.failed}, "
                f"postponed {r.postponed}" + (f" [{r.stopped_reason}]" if r.stopped_reason else "")
            )
