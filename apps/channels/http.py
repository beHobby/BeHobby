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
        budget = self.channel.daily_call_budget
        if budget and calls_last_24h(self.channel) >= budget:
            self._mark(Channel.Status.DEGRADED, f"Daily call budget of {budget} reached")
            raise BudgetExceeded(f"{self.channel}: daily call budget of {budget} reached")

        started = time.monotonic()
        status_code = None
        try:
            response = self.session.request(
                method, url, params=params, json=json, data=data, headers=headers, auth=auth,
                timeout=TIMEOUT_SECONDS,
            )
            status_code = response.status_code
        except requests.RequestException as exc:
            self._mark(Channel.Status.DOWN, f"{type(exc).__name__}: {exc}")
            raise ChannelUnavailable(f"{self.channel}: {exc}") from exc
        finally:
            ApiCall.objects.create(
                channel=self.channel, service=self.service, method=method,
                endpoint=(endpoint_label or url.split("?")[0])[:300], status_code=status_code,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        if status_code == 429 or status_code >= 500:
            self._mark(Channel.Status.DOWN, f"HTTP {status_code}")
            raise ChannelUnavailable(f"{self.channel}: HTTP {status_code}")
        if status_code >= 400:
            raise ChannelError(f"{self.channel}: HTTP {status_code}: {response.text[:500]}")
        self._mark(Channel.Status.OK, "")
        return response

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
