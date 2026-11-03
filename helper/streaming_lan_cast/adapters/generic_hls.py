"""Generic HLS Adapter: reverse proxies standard HLS playlists with CORS bypass and header replay."""

import json
import re
import threading

from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import ThreadingHTTPServer, _hls_variants, make_hls_proxy
from ..utils import log
from .base import BaseSourceAdapter


class GenericHlsAdapter(BaseSourceAdapter):
    """Universal adapter for standard HLS (.m3u8) streams."""

    def can_handle(self, args, target: str, hmap: dict) -> bool:
        source_url = args.media_url or args.url or ""
        u = source_url.split("?")[0].lower()
        if u.endswith(".m3u8") or ".m3u8?" in source_url.lower():
            return True
        if args.media_url:
            from ..core.engine import _classify_source
            k, _, _, _ = _classify_source(source_url, hmap)
            return k == "hls"
        return False

    def prepare(self, args, ip: str, caps, tv: str, hmap: dict, cleanups: list):
        from ..core.engine import _classify_source, _hls_is_vod

        source_url = args.media_url or args.url or ""
        vq = getattr(args, "quality", "best") or "best"

        # A sniffed HLS master + a resolution picked in the menu -> serve just that variant
        if args.media_url and re.match(r"\d+p", vq) and not getattr(args, "src_kind", ""):
            for v in _hls_variants(source_url, hmap):
                if v.get("quality") == vq and v.get("url"):
                    source_url = v["url"]
                    log(f"media: sniffed HLS -> variant {vq}")
                    break

        _, is_vod, _, is_ll = _classify_source(source_url, hmap)
        vod = is_vod or bool(getattr(args, "src_vod", False))

        marks = []
        if vod:
            marks.append("vod=1")
        elif is_ll:
            marks.append("ll=1")
        if getattr(args, "is_ts", False):
            marks.append("ts=1")

        local_url = f"http://{ip}:{args.port}/live.m3u8"
        if marks and not caps.needs_clean_url:
            local_url += "?" + "&".join(marks)

        mime = "application/x-mpegurl"
        title = args.title or args.url or source_url
        meta = didl_vod(local_url, title, mime) if vod else None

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

        handler = make_hls_proxy(source_url, hmap, tv=tv,
                                 quality="" if vq == "best" else vq,
                                 fallbacks=fbs, dvr_urls=dvrs)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: generic HLS reverse proxy server at {local_url} ({'VOD' if vod else 'Live'})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=vod,
                            meta=meta, httpd=httpd, cleanups=cleanups)
