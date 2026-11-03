"""Kick Adapter: resolves Kick.com streams and manages DVR window proxies."""

import json
import threading
import time

from ..core.session import MediaSession
from ..servers import (
    ThreadingHTTPServer,
    bind_server_with_fallback,
    make_hls_proxy,
)
from ..utils import log
from .base import BaseSourceAdapter


class KickAdapter(BaseSourceAdapter):
    """Source adapter for Kick live broadcasts."""

    def can_handle(self, args, target: str, hmap: dict) -> bool:
        page_url = args.url or ""
        return "kick.com" in page_url and not args.media_url

    def prepare(self, args, ip: str, caps, tv: str, hmap: dict, cleanups: list):
        from ..core.engine import _resolve_hls_url

        page_url = args.url or ""
        vq = getattr(args, "quality", None)
        resolved = _resolve_hls_url(page_url, vq, hmap)
        if not resolved:
            time.sleep(2.0)
            resolved = _resolve_hls_url(page_url, vq, hmap)

        if not resolved:
            log(f"kick: could not resolve stream for {page_url}")
            return None

        fbs, dvrs = [], []
        if getattr(args, "fallback_media", ""):
            try:
                fbs = json.loads(args.fallback_media)
            except Exception:
                pass
        if getattr(args, "dvr_media", ""):
            try:
                dvrs = json.loads(args.dvr_media)
            except Exception:
                pass

        marks = ["ll=1"]
        handler = make_hls_proxy(resolved, hmap, tv=tv,
                                 quality="" if vq == "best" else (vq or ""),
                                 fallbacks=fbs, dvr_urls=dvrs)
        httpd, port = bind_server_with_fallback(ip, args.port, handler)
        args.port = port

        local_url = f"http://{ip}:{port}/live.m3u8"
        if not caps.needs_clean_url:
            local_url += "?" + "&".join(marks)

        mime = "application/x-mpegurl"
        title = args.title or f"Kick: {page_url}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: kick HLS proxy server at {local_url}")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=False,
                            meta=None, httpd=httpd, cleanups=cleanups)
