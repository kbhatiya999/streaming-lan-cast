"""transcode-h264: an HLS VOD in a codec the device can't decode (AV1 on most TVs and the Pixel) is
re-encoded to H.264 + AAC on the fly and served to a Cast receiver as a static DASH MPD with the full
timeline (instant duration and seek; a far seek restarts the encoder there). Software x264, so the
source rendition is the tallest within the device's height limit, and the output is scaled to it."""

import os
import shutil
import tempfile
import threading
import time

from ..core.session import MediaSession
from ..media.renditions import choose
from ..servers import (
    _hls_duration,
    bind_server_with_fallback,
    _make_transcode_server,
    _start_transcode_h264,
    media_path,
)
from ..utils import _ffmpeg_bin, log
from .base import ParamSpec, Strategy


class TranscodeH264(Strategy):
    id = "transcode-h264"
    label = "Transcode to H.264"
    requests = "player"
    params = [ParamSpec("height", "enum", "device", "Output height", ["device", "1080", "720", "480"])]

    def accepts(self, src, caps):
        if caps.transport != "cast" or not caps.can_dash:
            return False, "serves DASH to a Cast receiver"
        if src is not None:
            if src.protocol != "hls":
                return False, "transcodes HLS sources"
            if not src.is_vod:
                return False, "transcodes recordings, not live streams"
            if not src.vcodecs:
                return False, "the source codec is unknown"
            if src.vcodecs & set(caps.vcodecs):
                return False, "the device decodes this source as is"
        if not _ffmpeg_bin():
            return False, "ffmpeg isn't installed"
        return True, "re-encodes to H.264 the device decodes"

    def start(self, ctx):
        caps, src = ctx.caps, ctx.src
        want = self.param(ctx, "height")
        max_h = int(want) if want != "device" else int(caps.max_height or 0)
        # the source to encode: the tallest within the output height (encoding 2160p in software to show
        # 720p would never keep up)
        url, label = ctx.target, (ctx.rendition.label if ctx.rendition else "the source")
        if src.is_master:
            choice = choose(src, caps, ctx.quality, accept=(lambda r: r.height <= max_h) if max_h else None)
            if choice.rendition:
                url, label = choice.rendition.url, choice.rendition.label
                log(f"transcode: source rendition {choice.rendition.label}" + (f" -> H.264 {max_h}p" if max_h else ""))
        root = tempfile.mkdtemp(prefix="slc-tc-")
        ctx.cleanups.append(lambda: shutil.rmtree(root, ignore_errors=True))
        tc = _start_transcode_h264(url, ctx.hmap, root, max_height=max_h, pacer=ctx.pacer)
        if not tc:
            log("transcode: ffmpeg didn't start (or the source playlist couldn't be read)")
            return None
        proc = tc[0]
        ctx.cleanups.append(lambda: proc.poll() is None and proc.terminate())
        duration = _hls_duration(url, ctx.hmap)
        if duration <= 0:
            log("transcode: the source duration is unknown; can't serve a seekable timeline")
            proc.terminate()
            return None
        state = {"proc": proc, "max_height": max_h}
        httpd, port = bind_server_with_fallback(
            ctx.ip, ctx.args.port, _make_transcode_server(root, duration, url, ctx.hmap, tv=ctx.tv, state=state, pacer=ctx.pacer))
        ctx.args.port = port
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # pre-buffer a lead of both tracks before LOAD: the source interleaves audio late
        lead = min(8, max(0, int(duration // 4) - 1))
        for _ in range(160):
            if (os.path.exists(os.path.join(root, f"seg_v_{lead:05d}.m4s"))
                    and os.path.exists(os.path.join(root, f"seg_a_{lead:05d}.m4s"))) or proc.poll() is not None:
                break
            time.sleep(0.5)
        if not os.path.exists(os.path.join(root, "seg_v_00000.m4s")):
            log("transcode: no output (ffmpeg failed)")
            httpd.shutdown()
            return None
        mpath = media_path(getattr(ctx.args, "url", ""), ctx.title, "mpd", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{ctx.args.port}{mpath}?vod=1&tc=1"
        log(f"transcode: {int(duration)}s VOD as H.264 DASH at {local_url}")
        session = MediaSession(local_url=local_url, mime_type="application/dash+xml", title=ctx.title, is_vod=True,
                               duration=float(duration), meta=None, httpd=httpd, cleanups=ctx.cleanups)
        session.rendition = f"{label} -> H.264" + (f" {max_h}p" if max_h else "")
        return session
