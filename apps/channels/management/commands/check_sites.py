from django.core.management.base import BaseCommand

from apps.channels.sitecheck import check_all


class Command(BaseCommand):
    help = ("Look at each marketplace's public home page (up, slow or down) for the Status page, and read "
            "BeSync's own monitor at HetrixTools.")

    def handle(self, *args, **options):
        for c in check_all():
            self.stdout.write(f"{c.channel.name}: {'up' if c.ok else 'DOWN'} {c.status_code or ''} {c.ms} ms {c.error}")
        from apps.core import health  # BeSync itself, as HetrixTools sees it (when HETRIX_API_KEY is set)

        health.record_deploy()
        p = health.poll()
        if p:
            self.stdout.write(f"BeSync (HetrixTools): {p.status or '?'} {p.uptime or ''} {p.error}")
