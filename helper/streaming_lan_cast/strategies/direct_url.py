"""direct-url: hand the renderer the CDN URL itself. Nothing runs here, so nothing is observed either;
only when pinned (a renderer that can't reach the stream through us, or for comparison)."""

import logging

from ..core.profile import WatchPolicy
from ..core.session import MediaSession
from ..drivers.dlna import didl, didl_hls, didl_vod
from ..utils import log
from .base import Strategy


class DirectUrl(Strategy):
    id = "direct-url"
    label = "Direct CDN URL"
    observability = "BLIND"
    requests = "outside-vpn"
    auto = False

    def accepts(self, src, caps):
        from ..utils.vpn import vpn_only
        if vpn_only():
            return False, "vpn_only: the renderer would fetch the CDN itself, outside the VPN"
        if not caps.direct_url:
            return False, "receiver profile doesn't take direct CDN URLs"
        if src is None:
            return True, "the renderer fetches the CDN itself"
        if src.protocol not in ("hls", "file"):
            return False, f"a {src.protocol} source has no single URL to hand over"
        if src.protocol == "hls" and src.container == "fmp4" and not caps.hls_fmp4:
            return False, "receiver rejects fMP4 playlists (hls_fmp4=False)"
        if src.auth.headers.get("Cookie") or src.auth.headers.get("Referer"):
            return True, "the renderer fetches the CDN itself (it won't send the site's Referer/Cookie)"
        return True, "the renderer fetches the CDN itself"

    def start(self, ctx):
        from ..utils.vpn import vpn_only
        if vpn_only():
            # a pin forces past accepts(); this one must never run while the policy is on
            log("direct-url: refused (vpn_only: the renderer isn't on the VPN)", logging.WARNING)
            return None
        vod = ctx.src.is_vod
        if ctx.src.protocol == "file":
            mime = "video/mp4"
            meta = didl_vod(ctx.target, ctx.title, mime)
        else:
            mime = "application/x-mpegurl"
            meta = didl_hls(ctx.target, ctx.title) if vod else didl(ctx.target, ctx.title)
        return MediaSession(local_url=ctx.target, mime_type=mime, title=ctx.title, is_vod=vod, meta=meta,
                            cleanups=ctx.cleanups,
                            watch_policy=WatchPolicy.RELAXED_SEEKABLE if vod else WatchPolicy.STRICT_LIVE)
