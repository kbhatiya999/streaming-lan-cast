"""proxied-hls: the receiver plays the HLS through our reverse proxy (headers replayed, CORS added, master
filtered to what the device plays, segments cached). Serves generic HLS, Twitch, Kick and YouTube live."""

import logging
import threading

from ..core.profile import WatchPolicy, low_latency_marks
from ..core.session import MediaSession
from ..drivers.dlna import didl, didl_hls, didl_vod
from ..media.renditions import bounded_request
from ..servers import bind_server_with_fallback, make_hls_proxy, media_path
from ..utils import log
from .base import ParamSpec, Strategy


class ProxiedHls(Strategy):
    id = "proxied-hls"
    label = "Proxied HLS"
    requests = "player"
    params = [ParamSpec("low_latency", "enum", "auto", "Low latency (ride the live edge)", ["auto", "on", "off"])]

    def accepts(self, src, caps):
        if not caps.can_hls:
            return False, "receiver doesn't play HLS"
        if src is None:
            return True, "HLS through the local proxy"
        if getattr(caps, "transport", "") == "dlna" and not getattr(caps, "hls_vod", False):
            return False, "renderer doesn't play HLS over DLNA (hls_vod=False)"
        if src.protocol != "hls":
            import os, json
            from ..config import PLAYLIST_FILE
            has_append = False
            if os.path.exists(PLAYLIST_FILE):
                try:
                    with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                        d = json.load(f)
                        has_append = (d.get("mode") == "append" and len(d.get("items", [])) > 1)
                except Exception:
                    pass
            if not has_append and not getattr(caps, "force_hls", False):
                return False, f"source is {src.protocol}, not HLS"
        elif src.container == "fmp4" and not caps.hls_fmp4:
            return False, "receiver rejects fMP4 playlists (hls_fmp4=False)"
        return True, "HLS through the local proxy"

    def start(self, ctx):
        src, caps, args = ctx.src, ctx.caps, ctx.args
        vod = src.is_vod
        marks = []
        if vod:
            marks.append("vod=1")
        ll = self.param(ctx, "low_latency")
        if ll == "on":
            marks.append("ll=1")
        elif ll == "auto" and src.timeline.low_latency:
            marks += low_latency_marks(caps, self.id)
        if marks and caps.needs_clean_url:
            log(f"{self.id}: clean-URL profile drops the URL markers {marks}", logging.WARNING)
        handler = make_hls_proxy(ctx.target, ctx.hmap, tv=ctx.tv, quality=bounded_request(ctx.quality, caps),
                                 fallbacks=ctx.extras.get("fallbacks") or [], dvr_urls=ctx.extras.get("dvr_urls") or [],
                                 caps=caps, pacer=ctx.pacer)
        httpd, port = bind_server_with_fallback(ctx.ip, args.port, handler)
        args.port = port
        mpath = media_path(getattr(args, "url", ""), ctx.title, "m3u8", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{mpath}"
        if marks and not caps.needs_clean_url:
            local_url += "?" + "&".join(marks)
        mime = "application/x-mpegurl"
        if ctx.extras.get("didl") == "vod-or-clean":
            # YouTube's form (as before the move): a file-like VOD item for a recording or a clean-URL
            # renderer, none otherwise. Which form 4XVR prefers for live hasn't been measured.
            meta = didl_vod(local_url, ctx.title, mime) if (vod or caps.needs_clean_url) else None
        elif ctx.extras.get("didl") == "none":
            meta = None                   # Twitch/Kick (as before the move)
        elif not ctx.is_cast:
            # DLNA: on-demand HLS DIDL for a VOD, a broadcast DIDL for live
            meta = didl_hls(local_url, ctx.title) if vod else didl(local_url, ctx.title)
        else:
            meta = didl_vod(local_url, ctx.title, mime) if vod else None
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: HLS reverse proxy at {local_url} ({'VOD' if vod else 'live'})")
        session = MediaSession(local_url=local_url, mime_type=mime, title=ctx.title, is_vod=vod,
                            duration=float(src.timeline.duration or 0), meta=meta, httpd=httpd,
                            cleanups=ctx.cleanups,
                            watch_policy=caps.watch_policy or (WatchPolicy.RELAXED_SEEKABLE if vod else WatchPolicy.STRICT_LIVE))
        session.playlist_items = getattr(handler, "playlist_items", [])
        slicer = getattr(handler, "_mp4_slicer", None)
        if slicer is not None:
            session.add_cleanup(slicer.close)
        return session
