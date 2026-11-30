"""hls-file: a finished HLS video (TS segments, plain or AES-128) served to a DLNA renderer as ONE seekable
MPEG-TS file, for a renderer whose HLS player fails (4XVR on the Quest).

The renderer gets a file with a known length and byte ranges (servers/hls_file.py), so its own seek bar
works, and so does the popup's DLNA Seek. Only the segments a request covers are fetched. Live HLS, fMP4
and SAMPLE-AES can't be laid out this way; start() then returns None and the selector moves on to hls-ts
(the continuous stream).
"""

import html
import logging
import threading

from ..config import DLNA_VOD_CF, MIME
from ..core.session import MediaSession
from ..servers import bind_server_with_fallback, media_path
from ..servers.hls_file import HlsFile, NotServable, make_file_handler
from ..utils import log
from .base import Provides, Strategy


def didl_file(url, title, size, duration):
    s = int(duration)
    dur = f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}.000"
    return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="0" parentID="-1" restricted="1">'
            f"<dc:title>{html.escape(title)}</dc:title>"
            "<upnp:class>object.item.videoItem</upnp:class>"
            f'<res protocolInfo="http-get:*:{MIME}:{DLNA_VOD_CF}" size="{int(size)}" duration="{dur}">'
            f"{html.escape(url)}</res></item></DIDL-Lite>")


class HlsFileStrategy(Strategy):
    id = "hls-file"
    label = "HLS as a seekable TS file"
    requests = "measures"
    params = []

    def accepts(self, src, caps):
        if getattr(caps, "transport", "") != "dlna":
            return False, "for DLNA renderers"
        if src is not None and src.protocol != "hls":
            return False, f"source is {src.protocol}, not HLS"
        if src is not None and not src.is_vod:
            return False, "a live stream has no end to lay out as a file"
        rs = (src.renditions or []) if src is not None else []
        if rs and all(r.container == "fmp4" for r in rs):
            return False, "fMP4 segments aren't TS"
        if rs and all(r.vcodec == "av1" for r in rs):
            return False, "AV1 doesn't travel in MPEG-TS"
        if not getattr(caps, "hls_prefer_ts", False):
            return False, "renderer plays HLS itself (force to try a file instead)"
        return True, "finished HLS laid out as one seekable TS file"

    def provides(self, src):
        return Provides(seek="vod")

    def start(self, ctx):
        caps, args = ctx.caps, ctx.args
        r = ctx.rendition
        url = r.url if (r is not None and r.url and r.audio != "separate") else ctx.target
        try:
            hf = HlsFile(url, ctx.hmap, max_height=getattr(caps, "max_height", 0) or 0, pacer=ctx.pacer)
        except NotServable as e:
            log(f"hls-file: can't lay this out as a file ({e})", logging.WARNING)
            return None
        handler = make_file_handler(hf, ctx.tv)
        httpd, _ = bind_server_with_fallback(ctx.ip, args.port, handler)
        port = httpd.server_address[1]
        args.port = port
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        path = media_path(getattr(ctx.args, "url", ""), ctx.title, "ts", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{path}"
        ctx.cleanups.append(hf.close)
        log(f"media: HLS as a seekable file at {local_url} ({hf.size / 1e6:.0f} MB, {hf.duration / 60:.1f} min)")
        return MediaSession(local_url=local_url, mime_type=MIME, title=ctx.title, is_vod=True,
                            duration=hf.duration, meta=didl_file(local_url, ctx.title, hf.size, hf.duration),
                            httpd=httpd, cleanups=ctx.cleanups, watch_policy=caps.watch_policy)
