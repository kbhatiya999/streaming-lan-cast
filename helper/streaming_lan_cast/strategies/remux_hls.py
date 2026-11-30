"""remux-hls: separate video + audio files (YouTube's DASH formats) muxed by ffmpeg into a growing
MPEG-TS HLS (video copied, audio to AAC), for renderers without DASH; the full file downloads in
parallel so seeking is free once it lands."""

import os
import subprocess
import threading

from ..core.pipeline import MediaPipeline
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import _make_dir_server, bind_server_with_fallback, media_path
from ..config import NO_WINDOW
from ..utils import _ffmpeg_bin, _PDEATHSIG, log
from .base import Provides, Strategy


def _start_youtube_remux(yt, tmpdir, pipeline=None):
    """Remux the YouTube H.264 video + audio into a growing MPEG-TS HLS playlist in tmpdir: video is
    copied (no re-encode, so ~free) and audio -> AAC for broad HLS compatibility. Returns the ffmpeg
    Popen, or None if ffmpeg isn't installed. The child is killed with the helper (PDEATHSIG)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ua = yt["ua"]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-user_agent", ua, "-i", yt["video"],
           "-user_agent", ua, "-i", yt["audio"],
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    if pipeline is not None:
        return pipeline.spawn(cmd, tool="ffmpeg")
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


class RemuxHls(Strategy):
    id = "remux-hls"
    label = "Remux to HLS (ffmpeg)"
    requests = "reads-ahead"

    def accepts(self, src, caps):
        if src is not None and (src.protocol != "dash" or not src.separate_audio):
            return False, "needs separate video and audio files (a DASH source)"
        if not caps.can_hls:
            return False, "receiver doesn't play HLS"
        if not _ffmpeg_bin():
            return False, "ffmpeg isn't installed"
        return True, "ffmpeg muxes video + audio into HLS"

    def provides(self, src):
        return Provides(seek="vod", quality_switch="recast")

    def start(self, ctx):
        yt = ctx.extras.get("yt")
        if not yt:
            log(f"{self.id}: no video/audio format pair to remux")
            return None
        page_url = ctx.extras.get("page_url", "")
        pipeline = MediaPipeline(name="youtube")
        rf = pipeline.create_temp_dir()
        proc = _start_youtube_remux(yt, rf, pipeline=pipeline)
        if not proc:
            pipeline.close()
            return None
        log(f"media: youtube VOD -> ffmpeg HLS remux ({yt.get('height')}p)")
        if not pipeline.wait_for_file(os.path.join(rf, "index.m3u8"), timeout=15.0):
            log("media: youtube remux produced no output (ffmpeg failed)")
            pipeline.close()
            return None
        mime = "application/x-mpegurl"
        handler = _make_dir_server(rf, tv=ctx.tv)
        httpd, port = bind_server_with_fallback(ctx.ip, ctx.args.port, handler)
        ctx.args.port = port
        mpath = media_path(page_url or getattr(ctx.args, "url", ""), ctx.title, "m3u8", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{mpath}" + ("" if ctx.caps.needs_clean_url else "?vod=1")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand YouTube HLS server at {local_url} ({yt.get('height')}p)")
        return MediaSession(local_url=local_url, mime_type=mime, title=ctx.title, is_vod=True,
                            duration=float(yt.get("duration") or 0), meta=didl_vod(local_url, ctx.title, mime),
                            httpd=httpd, cleanups=ctx.cleanups, pipeline=pipeline,
                            extra={"yt_ff": proc, "yt_dir": rf, "seek_via": "recast"})
