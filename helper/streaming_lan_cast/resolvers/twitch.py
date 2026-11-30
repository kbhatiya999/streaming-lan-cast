"""Twitch.tv live stream resolver."""

import logging
import time
from typing import Dict, List, Optional

from ..core.session import DeviceCaps
from ..core.source import Auth, Rendition, Source, Timeline
from ..utils import log
from .base import BaseResolver


class TwitchResolver(BaseResolver):
    """Resolves Twitch live broadcasts into low-latency HLS stream sources."""

    @property
    def name(self) -> str:
        return "twitch"

    def can_resolve(self, url: str, hmap: Optional[Dict[str, str]] = None) -> bool:
        clean = (url or "").lower()
        return "twitch.tv" in clean

    def resolve(
        self,
        url: str,
        hmap: Optional[Dict[str, str]] = None,
        caps: Optional[DeviceCaps] = None,
        quality: Optional[str] = None,
        extra: Optional[Dict] = None,
    ) -> List[Source]:
        from ..core.engine import _resolve_hls_url

        headers = dict(hmap or {})
        vq = quality or "best"

        resolved = _resolve_hls_url(url, vq, headers, caps)
        if not resolved:
            time.sleep(1.5)
            resolved = _resolve_hls_url(url, vq, headers, caps)

        if not resolved:
            log(f"twitch: could not resolve stream for {url}", logging.WARNING)
            return []

        def _refresh():
            res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)
            return res[0] if res else None

        source = Source(
            protocol="hls",
            url=resolved,
            renditions=[Rendition(url=resolved, container="ts", id="source")],
            title=f"Twitch: {url}",
            timeline=Timeline(kind="live", low_latency=True),
            auth=Auth(headers=headers),
            resolver="twitch",
            refresh=_refresh,
            extras={"didl": "none"},
        )

        return [source]
