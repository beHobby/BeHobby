import signal
from django.core.management.base import BaseCommand

from apps.channels.adapters import adapter_for
from apps.channels.shadow import compare_inventory

from ._common import get_channel


class Command(BaseCommand):
    help = "Read a channel's listings, compare them with our stock and link lots. Sends nothing."

    def add_arguments(self, parser):
        parser.add_argument("channel", help='A channel name, or "all" (every marketplace that is not paused; nightly)')

    def handle(self, *args, channel, **options):
        # A closed SSH session or a service restart ends us with a signal: turn it into an exception
        # so the job run is marked failed instead of staying "running".
        def stop(signum, frame):
            raise SystemExit(f"stopped by signal {signum}")

        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, stop)
        if channel.lower() == "all":
            from apps.channels.models import Channel
            from apps.channels.status import HIDDEN_KINDS

            failed = []
            for ch in Channel.objects.exclude(kind__in=HIDDEN_KINDS).exclude(mode=Channel.Mode.PAUSED).order_by("name"):
                self.stdout.write(f"== {ch.name}")
                try:
                    for line in compare_inventory(ch, adapter_for(ch)).as_lines():
                        self.stdout.write(line)
                except Exception as exc:  # the job run is marked failed; the other channels still run
                    failed.append(ch.name)
                    self.stderr.write(f"{ch.name} failed: {exc}")
            if failed:
                raise SystemExit(1)
            return
        ch = get_channel(channel)
        adapter = adapter_for(ch)
        if hasattr(adapter, "progress"):
            def progress(done, total):
                if total is None:
                    self.stdout.write("  reading the product list...")
                else:
                    self.stdout.write(f"  read {done:,} of {total:,} products")
                self.stdout.flush()

            adapter.progress = progress
        report = compare_inventory(ch, adapter)
        for line in report.as_lines():
            self.stdout.write(line)
        self.stdout.write("Details: Status page > Marketplaces > See the differences.")
