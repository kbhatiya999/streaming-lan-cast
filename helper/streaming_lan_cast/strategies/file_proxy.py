"""file-proxy: a progressive file served through us with byte ranges, so the renderer can seek and the
site's headers are replayed."""

import json
import threading

from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import bind_server_with_fallback, make_file_vod_handler, media_path
from ..utils import log
from .base import Strategy


class FileProxy(Strategy):
    id = "file-proxy"
    label = "File through the local proxy"
    requests = "player"

    def accepts(self, src, caps):
        if src is not None and src.protocol != "file":
            return False, "needs a progressive file"
        return True, "byte-range proxy (seekable)"

    def start(self, ctx):
        ext = "webm" if ctx.target.split("?")[0].lower().endswith(".webm") else "mp4"
        mime = f"video/{ext}"
        duration = float(getattr(ctx.src.timeline, "duration", 0.0) or 0.0) if ctx.src else 0.0
        items = getattr(ctx, "items", None) or getattr(getattr(ctx, "args", None), "items", None)
        cands = []
        fb = getattr(getattr(ctx, "args", None), "fallback_media", "")
        if fb:
            if fb.startswith("["):
                try:
                    cands = json.loads(fb)
                except Exception:
                    pass
            else:
                cands = [c.strip() for c in fb.split(",") if c.strip()]
        if not cands and ctx.src and getattr(ctx.src, "renditions", None):
            cands = [r.url for r in ctx.src.renditions if r.url]
        handler = make_file_vod_handler(ctx.target, ctx.hmap, tv=ctx.tv, mime=mime, duration=duration, pacer=ctx.pacer, items=items, candidates=cands)
        httpd, port = bind_server_with_fallback(ctx.ip, ctx.args.port, handler)
        ctx.args.port = port
        path = media_path(getattr(ctx.args, "url", ""), ctx.title, ext, media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{path}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand direct file HTTP proxy at {local_url} ({mime})")
        return MediaSession(local_url=local_url, mime_type=mime, title=ctx.title, is_vod=True,
                            meta=didl_vod(local_url, ctx.title, mime), httpd=httpd, cleanups=ctx.cleanups)
