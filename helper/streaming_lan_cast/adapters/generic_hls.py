"""Generic HLS Adapter: reverse proxies standard HLS playlists with CORS bypass and header replay."""

import json
import re
import threading
import urllib.parse
import urllib.request

from ..core.profile import WatchPolicy
from ..core.session import MediaSession
from ..drivers.dlna import didl, didl_hls, didl_vod
from ..servers import (
    ThreadingHTTPServer,
    _hls_variants,
    bind_server_with_fallback,
    make_hls_proxy,
)
from ..utils import log
from .base import BaseSourceAdapter


def _h264_sibling(url: str, hdr_map: dict) -> str:
    """The non-AV1 rendition beside an AV1 media playlist named for its codec
    (e.g. 1080.av1.mp4.m3u8 -> 1080.mp4.m3u8 or 720p-av1.mp4 -> 720p.mp4), or "" when none.
    """
    parts = urllib.parse.urlsplit(url)
    candidates = []
    # Pattern 1: replace .av1 before extension
    p1 = re.sub(r"\.av1(?=\.[^/]*$)", "", parts.path, flags=re.IGNORECASE)
    if p1 != parts.path:
        candidates.append(p1)
    # Pattern 2: replace -av1 with -h264 or remove -av1
    p2 = re.sub(r"([.-])av1(?=[.,/_]|$)", r"\g<1>h264", parts.path, flags=re.IGNORECASE)
    if p2 != parts.path and p2 not in candidates:
        candidates.append(p2)
    p3 = re.sub(r"([.-])av1(?=[.,/_]|$)", "", parts.path, flags=re.IGNORECASE)
    if p3 != parts.path and p3 not in candidates:
        candidates.append(p3)

    if not candidates:
        return ""

    from ..servers.transcode import _hls_video_codec
    hdrs = dict(hdr_map or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0")

    for cand_path in candidates:
        sib = urllib.parse.urlunsplit(parts._replace(path=cand_path))
        try:
            with urllib.request.urlopen(urllib.request.Request(sib, headers=hdrs), timeout=8) as r:
                body = r.read(65536).decode("utf-8", "replace")
                if "#EXTINF" in body or "#EXTM3U" in body:
                    if _hls_video_codec(sib, hdr_map) != "av1":
                        return sib
        except Exception:
            continue
    return ""


class GenericHlsAdapter(BaseSourceAdapter):
    """Universal adapter for standard HLS (.m3u8) streams."""

    def can_handle(self, args, target: str, hmap: dict) -> bool:
        source_url = args.media_url or args.url or ""
        u = source_url.split("?")[0].lower()
        is_hls = u.endswith(".m3u8") or ".m3u8?" in source_url.lower()
        if not is_hls and args.media_url:
            from ..core.engine import _classify_source
            k, _, _, _ = _classify_source(source_url, hmap)
            is_hls = (k == "hls")
        if not is_hls:
            return False

        # If targeting DLNA without native HLS VOD capability:
        # Legacy/generic DLNA TVs cannot parse .m3u8 playlists.
        # Fall back to StreamlinkPipeAdapter for continuous MPEG-TS pipe streaming.
        if not getattr(args, "cast", False) and getattr(args, "tv", ""):
            from ..core.profile import DeviceProfileRegistry
            prof_name = getattr(args, "profile", "") or getattr(args, "tv", "")
            profile = (DeviceProfileRegistry.get(prof_name)
                       if getattr(args, "profile", "")
                       else DeviceProfileRegistry.resolve(name=prof_name))
            if not profile.can_dlna_hls_vod and not getattr(args, "force_hls", False):
                return False

        return True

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

        # Codec negotiation: if source is AV1 and target device lacks AV1 decoder
        if "av1" not in caps.supported_codecs:
            from ..servers.transcode import _hls_video_codec
            if _hls_video_codec(source_url, hmap) == "av1":
                sib = _h264_sibling(source_url, hmap)
                if sib:
                    log(f"dlna: AV1 source detected -> swapped to compatible H.264 rendition: {sib}")
                    source_url = sib
                else:
                    log("dlna: AV1 source detected, but no H.264 sibling found; proceeding with original")

        _, is_vod, _, is_ll = _classify_source(source_url, hmap)
        vod = is_vod or bool(getattr(args, "src_vod", False))

        marks = []
        if vod:
            marks.append("vod=1")
        elif is_ll:
            marks.append("ll=1")
        if getattr(args, "is_ts", False):
            marks.append("ts=1")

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
        httpd, port = bind_server_with_fallback(ip, args.port, handler)
        args.port = port

        local_url = f"http://{ip}:{port}/live.m3u8"
        if marks and not caps.needs_clean_url:
            local_url += "?" + "&".join(marks)

        mime = "application/x-mpegurl"
        title = args.title or args.url or source_url

        if not getattr(args, "cast", False):
            # DLNA target: use didl_hls for seekable on-demand HLS, else standard live broadcast didl
            meta = didl_hls(local_url, title) if vod else didl(local_url, title)
        else:
            meta = didl_vod(local_url, title, mime) if vod else None

        watch_policy = caps.watch_policy or (WatchPolicy.RELAXED_SEEKABLE if vod else WatchPolicy.STRICT_LIVE)

        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: generic HLS reverse proxy server at {local_url} ({'VOD' if vod else 'Live'})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=vod,
                            meta=meta, httpd=httpd, cleanups=cleanups, watch_policy=watch_policy)
