"""screen-cast: convert live browser capture chunks into H.264+AAC HLS or MPEG-TS."""

import json
import urllib.parse

from ..core.profile import WatchPolicy
from ..core.session import MediaSession
from ..drivers.dlna import didl, didl_hls
from ..servers.screen_server import start_screen_hls, start_screen_ts
from ..utils import _ffmpeg_bin
from .base import Strategy


class ScreenCast(Strategy):
    id = "screen-cast"
    label = "Tab / Screen Cast"
    observability = "ACTIVE"
    auto = False

    def accepts(self, src, caps):
        if not _ffmpeg_bin():
            return False, "ffmpeg is not installed"
        if src is not None and getattr(src, "protocol", "") != "screen":
            return False, f"screen-cast expects live capture input, not {src.protocol}"
        return True, "encodes live browser tab/screen capture to H.264 + AAC"

    def _capture_meta(self, ctx):
        width = 0
        height = 0
        fps = 30

        raw_params = getattr(ctx.args, "params", "") if ctx.args is not None else ""
        if isinstance(raw_params, str) and raw_params.strip():
            try:
                p = json.loads(raw_params)
                if isinstance(p, dict):
                    width = int(p.get("w") or p.get("width") or 0)
                    height = int(p.get("h") or p.get("height") or 0)
                    fps = int(p.get("fps") or 30)
            except Exception:
                pass

        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(ctx.target or "").query)
            if not width and q.get("w"):
                width = int(q["w"][0])
            if not height and q.get("h"):
                height = int(q["h"][0])
            if q.get("fps"):
                fps = int(q["fps"][0])
        except Exception:
            pass

        return width, height, max(15, min(60, fps or 30))

    def start(self, ctx):
        caps = ctx.caps
        width, height, fps = self._capture_meta(ctx)
        max_h = int(getattr(caps, "max_height", 0) or 0)
        port = int(getattr(ctx.args, "port", 0) or 0)
        use_ts = bool(getattr(caps, "hls_prefer_ts", False) or not getattr(caps, "can_hls", True))

        if use_ts:
            httpd, local_url, pipeline = start_screen_ts(
                ctx.target,
                ip=ctx.ip,
                port=port,
                tv=ctx.tv,
                title=ctx.title,
                width=width,
                height=height,
                fps=fps,
                max_height=max_h,
            )
            if not httpd or not local_url:
                return None
            mime = "video/mp2t"
            meta = didl(local_url, ctx.title)
        else:
            httpd, local_url, pipeline = start_screen_hls(
                ctx.target,
                ip=ctx.ip,
                port=port,
                tv=ctx.tv,
                title=ctx.title,
                width=width,
                height=height,
                fps=fps,
                max_height=max_h,
            )
            if not httpd or not local_url:
                return None
            mime = getattr(caps, "hls_mime_type", None) or "application/vnd.apple.mpegurl"
            meta = didl_hls(local_url, ctx.title, mime=mime)

        sess = MediaSession(
            local_url=local_url,
            mime_type=mime,
            title=ctx.title,
            is_vod=False,
            meta=meta,
            httpd=httpd,
            pipeline=pipeline,
            cleanups=list(ctx.cleanups or []),
            watch_policy=caps.watch_policy or WatchPolicy.STRICT_LIVE,
            strategy=self.id,
        )
        sess.rendition = f"{height}p H.264 {'TS' if use_ts else 'HLS'}" if height > 0 else f"Live H.264 {'TS' if use_ts else 'HLS'}"
        return sess
