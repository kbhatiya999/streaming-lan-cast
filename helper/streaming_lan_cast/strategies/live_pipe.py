"""live-pipe: streamlink produces the stream's bytes (a site no other way reaches, or a renderer
without HLS). live-pipe serves a live MPEG-TS stream."""

import threading

from ..core.session import MediaSession
from ..servers import bind_server_with_fallback, make_handler, media_path
from ..utils import _ffmpeg_bin, log
from .base import Strategy


def _streamlink_flags(args):
    sl = ["--hls-live-edge", str(args.live_edge), "--hls-segment-stream-data",
          "--stream-segment-threads", str(args.threads), "--hls-playlist-reload-time", "live-edge",
          "--ringbuffer-size", args.ringbuffer]
    extra = []
    cfg = getattr(args, "_header_cfg", "")
    if cfg:
        extra += ["--config", cfg]
    if args.insecure:
        extra += ["--http-no-ssl-verify"]
    return sl, extra


def _needs_clock_remux(src, url):
    """Determines if a streamlink MPEG-TS live pipe needs FFmpeg PCR clock remuxing."""
    if src and getattr(src, "needs_clock", False):
        return True
    from ..sites import SiteRegistry
    return SiteRegistry.resolve(url or "").id == "youtube"


class LivePipe(Strategy):
    id = "live-pipe"
    label = "Live MPEG-TS pipe (streamlink)"
    requests = "player"

    def accepts(self, src, caps):
        if src is None:
            return True, "streamlink pipes the live stream as MPEG-TS"
        if src.protocol == "pipe":
            if src.is_vod:
                return False, "streamlink pipe is only for live streams"
            return True, "streamlink pipes the live stream as MPEG-TS"
        return False, "for a stream only streamlink can produce"

    def start(self, ctx):
        from ..core.engine import _proto_target
        args = ctx.args
        sl, extra = _streamlink_flags(args)
        remux = _ffmpeg_bin() if _needs_clock_remux(ctx.src, args.url) else None
        target = _proto_target(ctx.target)
        handler = make_handler(target, args.quality, sl, extra, tv=ctx.tv, remux=remux or "")
        httpd, port = bind_server_with_fallback(ctx.ip, args.port, handler)
        args.port = port
        path = media_path(getattr(args, "url", ""), ctx.title, "ts", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{path}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: live HTTP server at {local_url} (live-edge={args.live_edge}, quality={args.quality}"
            + (", remuxed with a clock" if remux else "") + ")")
        return MediaSession(local_url=local_url, mime_type="video/mp2t", title=ctx.title, is_vod=False,
                            meta=None, httpd=httpd, cleanups=ctx.cleanups)
