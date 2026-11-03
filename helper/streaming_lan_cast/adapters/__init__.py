"""Source stream adapters registry for streaming-lan-cast."""

from .base import BaseSourceAdapter
from .generic_file import GenericFileAdapter
from .generic_hls import GenericHlsAdapter
from .kick import KickAdapter
from .streamlink_pipe import StreamlinkPipeAdapter
from .twitch import TwitchAdapter
from .youtube import YouTubeAdapter

# Priority order: specialized platform adapters first, generic protocol proxies next, fallback pipe last
ADAPTER_REGISTRY = [
    YouTubeAdapter(),
    TwitchAdapter(),
    KickAdapter(),
    GenericFileAdapter(),
    GenericHlsAdapter(),
    StreamlinkPipeAdapter(),
]


def get_adapter(args, target: str, hmap: dict) -> BaseSourceAdapter:
    """Finds the first adapter that can handle the target request."""
    for adapter in ADAPTER_REGISTRY:
        if adapter.can_handle(args, target, hmap):
            return adapter
    return ADAPTER_REGISTRY[-1]


__all__ = [
    "BaseSourceAdapter",
    "YouTubeAdapter",
    "TwitchAdapter",
    "KickAdapter",
    "GenericFileAdapter",
    "GenericHlsAdapter",
    "StreamlinkPipeAdapter",
    "ADAPTER_REGISTRY",
    "get_adapter",
]
