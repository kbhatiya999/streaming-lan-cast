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
        from ..media.probe import probe_hls

        headers = dict(hmap or {})
        vq = quality or "best"

        resolved = _resolve_hls_url(url, vq, headers, caps)
        if not resolved:
            time.sleep(1.5)
            resolved = _resolve_hls_url(url, vq, headers, caps)

        if not resolved:
            log(f"twitch: could not resolve stream for {url}", logging.WARNING)
            return []

        probed = probe_hls([resolved], headers, probe_media=True, guess=False)
        tl = probed.timeline
        if tl.kind == "unknown":
            is_vod_url = any(tok in (url or "").lower() for tok in ("/videos/", "/video/", "/clip/"))
            tl = Timeline(kind="vod" if is_vod_url else "live", low_latency=not is_vod_url)
        elif tl.kind == "live":
            tl = Timeline(kind="live", window_s=tl.window_s, low_latency=True)
        else:
            tl = Timeline(kind=tl.kind, duration=tl.duration, window_s=tl.window_s, low_latency=False)

        rends = probed.renditions or [Rendition(url=resolved, container=probed.container or "ts", id="source")]

        def _refresh():
            res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)
            return res[0] if res else None

        source = Source(
            protocol="hls",
            url=resolved,
            renditions=rends,
            title=f"Twitch: {url}",
            timeline=tl,
            auth=Auth(headers=headers, encryption=probed.auth.encryption),
            resolver="twitch",
            castable=probed.castable,
            reason=probed.reason,
            refresh=_refresh,
            extras={"didl": "vod-or-clean" if tl.kind == "vod" else "none", "page_url": url},
        )

        return [source]
