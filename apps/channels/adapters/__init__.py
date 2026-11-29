from apps.channels.models import Channel

from .base import ChannelAdapter, RemoteLot, RemoteOrder, RemoteOrderLine


def adapter_for(channel: Channel, session=None) -> ChannelAdapter:
    from .bricklink import BrickLinkAdapter
    from .brickowl import BrickOwlAdapter
    from .woocommerce import WooCommerceAdapter

    classes = {
        Channel.Kind.BRICKLINK: BrickLinkAdapter,
        Channel.Kind.BRICKOWL: BrickOwlAdapter,
        Channel.Kind.WOOCOMMERCE: WooCommerceAdapter,
    }
    try:
        cls = classes[channel.kind]
    except KeyError:
        raise ValueError(f"No adapter for channel kind {channel.kind!r}") from None
    return cls(channel, session=session)


__all__ = ["ChannelAdapter", "RemoteLot", "RemoteOrder", "RemoteOrderLine", "adapter_for"]
