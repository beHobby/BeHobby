"""Outgoing HTTP for every channel.

Each call is logged in ApiCall, checked against the channel's daily budget, and updates
the channel's health. When a platform does not answer, the channel is marked down and a
ChannelUnavailable error is raised; callers leave their work queued and try again later,
so nothing is lost while BrickLink, BrickOwl or the shop is offline.
"""

import time
from datetime import timedelta

import requests
from django.utils import timezone

from apps.core.version import USER_AGENT

from .models import ApiCall, Channel

TIMEOUT_SECONDS = 30


class ChannelError(Exception):
    """The platform answered, but refused the request (bad data, unknown lot...)."""


class ChannelUnavailable(ChannelError):
    """The platform could not be reached or is failing (timeouts, 5xx, rate limit)."""


class BudgetExceeded(ChannelUnavailable):
    """Our own daily call budget for this channel is used up."""


def calls_last_24h(channel: Channel) -> int:
    return ApiCall.objects.filter(channel=channel, at__gte=timezone.now() - timedelta(hours=24)).count()


class Transport:
    """Thin wrapper around requests. Tests replace `session` with a fake."""

    def __init__(self, channel: Channel, service: str, session=None):
        self.channel = channel
        self.service = service
        self.session = session or requests.Session()

    def request(self, method: str, url: str, *, params=None, json=None, data=None, headers=None, auth=None,
                endpoint_label: str | None = None):
        self._check_budget(1)
        call = {"method": method, "url": url, "params": params, "json": json, "data": data, "headers": headers,
                "auth": auth, "endpoint_label": endpoint_label}
        return self._finish(call, self._send(call))

    def request_many(self, calls: list[dict], *, workers: int = 8) -> list:
        """Send several requests at once (same keys as request()). Answers come back in order.

        Only the HTTP part runs in threads; logging and health checks stay in this thread,
        so the database is used from one connection. Raises like request() at the first
        failed answer.
        """
        from concurrent.futures import ThreadPoolExecutor

        if not calls:
            return []
        self._check_budget(len(calls))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(self._send, calls))
        return [self._finish(call, outcome) for call, outcome in zip(calls, outcomes)]

    def _check_budget(self, needed: int):
        budget = self.channel.daily_call_budget
        if budget and calls_last_24h(self.channel) + needed > budget:
            self._mark(Channel.Status.DEGRADED, f"Daily call budget of {budget} reached")
            raise BudgetExceeded(f"{self.channel}: daily call budget of {budget} reached")

    def _send(self, call: dict):
        """HTTP only, no database: safe to run in a thread. Returns (response or exception, duration ms)."""
        started = time.monotonic()
        try:
            result = self.session.request(
                call["method"], call["url"], params=call.get("params"), json=call.get("json"),
                data=call.get("data"), headers={"User-Agent": USER_AGENT, **(call.get("headers") or {})}, auth=call.get("auth"), timeout=TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            result = exc
        return result, int((time.monotonic() - started) * 1000)

    def _finish(self, call: dict, outcome):
        result, duration_ms = outcome
        failed = isinstance(result, Exception)
        ApiCall.objects.create(
            channel=self.channel, service=self.service, method=call["method"],
            endpoint=(call.get("endpoint_label") or call["url"].split("?")[0])[:300],
            status_code=None if failed else result.status_code, duration_ms=duration_ms,
        )
        if failed:
            self._mark(Channel.Status.DOWN, f"{type(result).__name__}: {result}")
            raise ChannelUnavailable(f"{self.channel}: {result}") from result
        status_code = result.status_code
        if status_code == 429 or status_code >= 500:
            self._mark(Channel.Status.DOWN, f"HTTP {status_code}")
            raise ChannelUnavailable(f"{self.channel}: HTTP {status_code}")
        if status_code >= 400:
            raise ChannelError(f"{self.channel}: HTTP {status_code}: {result.text[:500]}")
        self._mark(Channel.Status.OK, "")
        return result

    def _mark(self, status: str, error: str):
        fields = {"status": status, "last_error": error[:2000]}
        if status == Channel.Status.OK:
            fields["last_ok_at"] = timezone.now()
            if self.channel.status == Channel.Status.OK and not self.channel.last_error:
                # Healthy already: only refresh last_ok_at, at most once a minute.
                if self.channel.last_ok_at and timezone.now() - self.channel.last_ok_at < timedelta(minutes=1):
                    return
        Channel.objects.filter(pk=self.channel.pk).update(**fields)
        for key, value in fields.items():
            setattr(self.channel, key, value)
