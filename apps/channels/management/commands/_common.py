from django.core.management.base import CommandError

from apps.channels.models import Channel


def get_channel(name: str) -> Channel:
    try:
        return Channel.objects.get(name__iexact=name)
    except Channel.DoesNotExist:
        names = ", ".join(Channel.objects.values_list("name", flat=True)) or "none, run setup_channels"
        raise CommandError(f"No channel {name!r}. Channels: {names}") from None
