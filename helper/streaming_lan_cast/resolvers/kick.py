"""Kick.com live stream and DVR replay window resolver."""

import json
import logging
import time
from typing import Dict, List, Optional

from ..core.session import DeviceCaps
from ..core.source import Auth, Rendition, Source, Timeline
from ..utils import log
from .base import BaseResolver


class KickResolver(BaseResolver):
    """Resolves Kick live broadcasts with DVR time-shifting into typed HLS sources."""

    @property
    def name(self) -> str:
        return "kick"

    def can_resolve(self, url: str, hmap: Optional[Dict[str, str]] = None) -> bool:
        clean = (url or "").lower()
        return "kick.com" in clean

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
        extra_dict = dict(extra or {})
        vq = quality or "best"

        resolved = _resolve_hls_url(url, vq, headers, caps)
        if not resolved:
            time.sleep(1.5)
            resolved = _resolve_hls_url(url, vq, headers, caps)

        if not resolved:
            log(f"kick: could not resolve stream for {url}", logging.WARNING)
            return []

        fbs, dvrs = [], []
        if extra_dict.get("fallback_media"):
            try:
                fbs = json.loads(extra_dict["fallback_media"])
            except Exception:
                pass
        if extra_dict.get("dvr_media"):
            try:
                dvrs = json.loads(extra_dict["dvr_media"])
            except Exception:
                pass

        def _refresh():
            res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)
            return res[0] if res else None

        source = Source(
            protocol="hls",
            url=resolved,
            renditions=[Rendition(url=resolved, container="ts", id="source")],
            title=f"Kick: {url}",
            timeline=Timeline(kind="live", low_latency=True),
            dvr_urls=dvrs,
            auth=Auth(headers=headers),
            resolver="kick",
            refresh=_refresh,
            extras={"didl": "none", "fallbacks": fbs, "dvr_urls": dvrs},
        )

        for fb in fbs:
            if fb and fb != resolved:
                source.alternates.append(
                    Source(
                        protocol="hls",
                        url=fb,
                        renditions=[Rendition(url=fb, container="ts", id="source")],
                        title=f"Kick (Fallback): {url}",
                        timeline=Timeline(kind="live", low_latency=True),
                        auth=Auth(headers=headers),
                        resolver="kick-fallback",
                    )
                )

        return [source]
