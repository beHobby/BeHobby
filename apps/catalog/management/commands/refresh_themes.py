from django.core.management.base import BaseCommand

from apps.catalog import themes


class Command(BaseCommand):
    help = ("Fill the BrickLink category tree (1 BrickLink call) and the Brickset theme of sets in stock "
            "(Brickset key in CHANNEL_BRICKSET_API_KEY).")

    def add_arguments(self, parser):
        parser.add_argument("--calls", type=int, default=themes.BRICKSET_CALLS, help="Maximum Brickset calls")
        parser.add_argument("--skip-bricklink", action="store_true")
        parser.add_argument("--skip-brickset", action="store_true")

    def handle(self, *args, calls, skip_bricklink, skip_brickset, **options):
        failed = False
        if not skip_bricklink:
            try:
                self.stdout.write(f"BrickLink categories: {themes.refresh_bl_categories()} parents set")
            except Exception as exc:  # keep going with Brickset
                failed = True
                self.stderr.write(f"BrickLink categories failed: {exc}")
        if not skip_brickset:
            try:
                r = themes.refresh_brickset_themes(max_calls=calls)
            except Exception as exc:
                failed = True
                self.stderr.write(f"Brickset themes failed: {exc}")
            else:
                self.stdout.write(f"Brickset: {r.found} themes found, {r.missing} not on Brickset, {r.calls} calls, "
                                  f"{r.left} still to ask" + (f"; stopped: {r.stopped}" if r.stopped else ""))
        if failed:
            raise SystemExit(1)
