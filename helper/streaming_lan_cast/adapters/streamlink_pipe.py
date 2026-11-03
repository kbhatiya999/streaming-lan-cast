"""Streamlink Pipe Adapter: universal fallback serving live streams as MPEG-TS pipe or spooled VOD."""

import os
import shutil
import threading
import time

from ..config import MIME, VOD_PULL_WAIT, VOD_SPOOL_DIR
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import (
    ThreadingHTTPServer,
    VodSpool,
    bind_server_with_fallback,
    make_handler,
    make_vod_handler,
)
from ..utils import _ffmpeg_bin, _streamlink_cmd, log
from .base import BaseSourceAdapter


class StreamlinkPipeAdapter(BaseSourceAdapter):
    """Universal fallback adapter using streamlink to stream live chunked MPEG-TS or spooled VOD."""

    def can_handle(self, args, target: str, hmap: dict) -> bool:
        return True  # Fallback for all remaining streams

    def prepare(self, args, ip: str, caps, tv: str, hmap: dict, cleanups: list):
        page_url = args.url or ""
        media_url = args.media_url or ""
        target = media_url or page_url
        is_yt = any(h in page_url for h in ("youtube.com", "youtu.be"))
        vod = bool(getattr(args, "src_vod", False))

        sl_flags = ["--hls-live-edge", str(args.live_edge),
                    "--hls-segment-stream-data",
                    "--stream-segment-threads", str(args.threads),
                    "--hls-playlist-reload-time", "live-edge",
                    "--ringbuffer-size", args.ringbuffer]

        extra_sl = []
        cfg = getattr(args, "_header_cfg", "")
        if cfg:
            extra_sl += ["--config", cfg]
        if args.insecure:
            extra_sl += ["--http-no-ssl-verify"]

        # Never spool gigabytes of HLS playlists to disk; stream as live progressive pipe
        # if ever falling back to this adapter.
        is_hls = ".m3u8" in target.lower()
        if vod and not is_hls:
            needs_remux = is_yt or ("av1" not in caps.supported_codecs)
            remux = _ffmpeg_bin() if needs_remux else None
            shutil.rmtree(VOD_SPOOL_DIR, ignore_errors=True)
            os.makedirs(VOD_SPOOL_DIR, exist_ok=True)
            cleanups.append(lambda: shutil.rmtree(VOD_SPOOL_DIR, ignore_errors=True))
            spool = VodSpool(_streamlink_cmd(*sl_flags, *extra_sl, "--stdout", "--", target, args.quality),
                             os.path.join(VOD_SPOOL_DIR, "source"), remux=remux or "")
            t0 = time.monotonic()
            spool.wait_past(4 * 1024 * 1024, timeout=8)
            log(f"media: vod {'pulled' if spool.done else 'buffer ready after'} {time.monotonic() - t0:.1f}s "
                f"({spool.size // 1024}KB) before Play")
            ext = 'mp4' if spool.mime == 'video/mp4' else 'ts'
            mime = spool.mime or MIME
            handler = make_vod_handler(spool, tv=tv)
            httpd, port = bind_server_with_fallback(ip, args.port, handler)
            args.port = port
            local_url = f"http://{ip}:{port}/video.{ext}"
            title = args.title or page_url
            meta = didl_vod(local_url, title, mime)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            log(f"media: on-demand spooled HTTP server at {local_url} ({mime}, quality={args.quality})")
            return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                                meta=meta, httpd=httpd, cleanups=cleanups)
        else:
            remux = _ffmpeg_bin() if is_yt else None
            handler = make_handler(target, args.quality, sl_flags, extra_sl, tv=tv, remux=remux or "")
            httpd, port = bind_server_with_fallback(ip, args.port, handler)
            args.port = port
            local_url = f"http://{ip}:{port}/live.ts"
            mime = "video/mp2t"
            title = args.title or f"LIVE: {page_url}"
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            log(f"media: live HTTP server at {local_url} (live-edge={args.live_edge}, quality={args.quality}"
                + (", remuxed with a clock" if remux else "") + ")")
            return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=False,
                                meta=None, httpd=httpd, cleanups=cleanups)
