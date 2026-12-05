"""Progress of a long request, shown as "9/120" on the please-wait overlay (templates/inventory/_wait.html).

The request gets a key from the browser (form field progress_key) and reports steps; the browser polls
inventory:progress. Stored in the database so every web worker sees it."""

from __future__ import annotations

import re
from datetime import timedelta

from django.utils import timezone

KEY = re.compile(r"^[A-Za-z0-9_-]{8,40}$")


class Tracker:
    def __init__(self, key: str | None):
        self.key = key if key and KEY.match(key) else None
        self.done = self.total = 0
        self.text = ""

    def __call__(self, done: int | None = None, total: int | None = None, text: str | None = None, *, add: int = 0):
        """Report: tracker(done=3, total=8, text="Set inventories"), or tracker(add=1)."""
        if done is not None:
            self.done = done
        self.done += add
        if total is not None:
            self.total = total
        if text is not None:
            self.text = text
        if not self.key:
            return
        from .models import Progress

        Progress.objects.update_or_create(key=self.key, defaults={
            "done": self.done, "total": max(self.total, self.done), "text": self.text[:200]})


def tracker(request) -> Tracker:
    """A tracker for this request (does nothing without a progress_key); clears rows older than a day."""
    key = request.POST.get("progress_key") or request.GET.get("progress_key")
    t = Tracker(key)
    if t.key:
        from .models import Progress

        Progress.objects.filter(updated_at__lt=timezone.now() - timedelta(days=1)).delete()
    return t


def read(key: str) -> dict:
    from .models import Progress

    row = Progress.objects.filter(key=key).first() if key and KEY.match(key) else None
    return {"done": row.done, "total": row.total, "text": row.text} if row else {"done": 0, "total": 0, "text": ""}
