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
        from ..media.probe import probe_hls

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
            title=f"Kick: {url}",
            timeline=tl,
            dvr_urls=dvrs,
            auth=Auth(headers=headers, encryption=probed.auth.encryption),
            resolver="kick",
            castable=probed.castable,
            reason=probed.reason,
            refresh=_refresh,
            extras={
                "didl": "vod-or-clean" if tl.kind == "vod" else "none",
                "fallbacks": fbs,
                "dvr_urls": dvrs,
                "page_url": url,
            },
        )

        for fb in fbs:
            if fb and fb != resolved:
                source.alternates.append(
                    Source(
                        protocol="hls",
                        url=fb,
                        renditions=[Rendition(url=fb, container=probed.container or "ts", id="source")],
                        title=f"Kick (Fallback): {url}",
                        timeline=Timeline(kind=tl.kind, duration=tl.duration, window_s=tl.window_s, low_latency=tl.low_latency),
                        auth=Auth(headers=headers),
                        resolver="kick-fallback",
                    )
                )

        return [source]
