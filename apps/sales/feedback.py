"""Buyer feedback from the marketplaces (BrickLink: praise / neutral / complaint), kept on the customer.

Shown on the order page next to "Customer since", to spot brand-new accounts (no feedback yet) and buyers with
complaints before shipping. One BrickLink call per buyer, refreshed at most once a week.
"""

from datetime import timedelta

from django.utils import timezone

MAX_AGE = timedelta(days=7)
NEW_BUYER_BELOW = 5  # fewer feedbacks than this: a new account, be careful
ONLINE = True  # tests switch this off so pages never call BrickLink for real


def stale(customer, kind: str) -> bool:
    checked = (customer.feedback or {}).get(kind, {}).get("checked")
    if not checked:
        return True
    from datetime import datetime

    return timezone.now() - datetime.fromisoformat(checked) > MAX_AGE


def refresh(customer, channel, force: bool = False, adapter=None) -> dict | None:
    """Fetch this buyer's feedback on the channel's marketplace when older than a week. Returns the totals, or
    None when the marketplace doesn't give them (only BrickLink does) or the call fails."""
    from apps.channels.adapters import adapter_for

    username = (customer.channel_usernames or {}).get(channel.kind)
    if channel.kind != "bricklink" or not username:
        return None
    if not force and not stale(customer, channel.kind):
        return customer.feedback[channel.kind]
    if adapter is None and not ONLINE:
        return (customer.feedback or {}).get(channel.kind)
    try:
        totals = (adapter or adapter_for(channel)).member_feedback(username)
    except Exception:  # noqa: BLE001 - no credentials, network...: never break the order page for this
        return (customer.feedback or {}).get(channel.kind)
    totals["checked"] = timezone.now().isoformat()
    customer.feedback = {**(customer.feedback or {}), channel.kind: totals}
    customer.save(update_fields=["feedback", "updated_at"])
    return totals


def summary(customer, kind: str) -> dict | None:
    """What the order page shows: totals plus a warning level."""
    f = (customer.feedback or {}).get(kind) if customer else None
    if not f:
        return None
    total = f.get("praise", 0) + f.get("neutral", 0) + f.get("complaint", 0)
    return {**f, "total": total, "new": total < NEW_BUYER_BELOW, "complaints": f.get("complaint", 0) > 0}


def refresh_recent(channel, adapter=None, days: int = 2, limit: int = 50) -> int:
    """After an order import: fetch the feedback of buyers who ordered lately and weren't checked this week."""
    from .models import Customer

    since = timezone.now() - timedelta(days=days)
    done = 0
    for customer in (Customer.objects.filter(orders__channel=channel, orders__ordered_at__gte=since).distinct()
                     .order_by("-pk")):
        if done >= limit:
            break
        if stale(customer, channel.kind) and refresh(customer, channel, adapter=adapter) is not None:
            done += 1
    return done
