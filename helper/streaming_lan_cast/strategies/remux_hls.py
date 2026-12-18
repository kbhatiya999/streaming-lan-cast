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


def _start_youtube_remux(yt, tmpdir, pipeline=None, start_at=0.0):
    """Remux the YouTube H.264/HEVC video + audio into a growing MPEG-TS HLS playlist in tmpdir: video is
    copied (no re-encode, so ~free) and audio copied (when AAC) or encoded to AAC. Returns the ffmpeg
    Popen, or None if ffmpeg isn't installed. The child is killed with the helper (PDEATHSIG)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ua = yt.get("ua") or "Mozilla/5.0"
    in_video = yt["video"]
    in_audio = yt["audio"]
    if pipeline is not None and in_video.startswith(("http://", "https://")) and not in_video.startswith(("http://127.0.0.1", "http://localhost")):
        try:
            from ..servers.fetch import start_fetch_bridge
            targets = {"/v": in_video}
            if in_audio.startswith(("http://", "https://")) and not in_audio.startswith(("http://127.0.0.1", "http://localhost")):
                targets["/a"] = in_audio
            bmap, close_bridge = start_fetch_bridge(targets, default_headers={"User-Agent": ua})
            in_video = bmap.get("/v", in_video)
            in_audio = bmap.get("/a", in_audio)
            pipeline.add_cleanup(close_bridge)
        except Exception:
            pass
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y", "-user_agent", ua]
    if start_at and start_at > 0:
        cmd += ["-ss", f"{float(start_at):.3f}"]
    cmd += ["-i", in_video, "-user_agent", ua]
    if start_at and start_at > 0:
        cmd += ["-ss", f"{float(start_at):.3f}"]
    cmd += ["-i", in_audio, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy"]
    ac = str((yt.get("a") or {}).get("acodec") or yt.get("acodec") or "")
    if ac.startswith("mp4a") or ac == "aac":
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "160k"]
    cmd += [
        "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
        "-hls_flags", "independent_segments",
        "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
        os.path.join(tmpdir, "index.m3u8"),
    ]
    if pipeline is not None:
        return pipeline.spawn(cmd, tool="ffmpeg")
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


def _resolve_yt_for_remux(ctx):
    """Extract {video, audio, ua, height, duration, a} from ctx.extras['yt'] or ctx.src.renditions."""
    src = ctx.src
    ua = (ctx.hmap or {}).get("User-Agent") or "Mozilla/5.0"
    raw_yt = ctx.extras.get("yt")
    if raw_yt and raw_yt.get("video") and raw_yt.get("audio"):
        yt = dict(raw_yt)
        yt.setdefault("ua", ua)
        yt["duration"] = float(yt.get("duration") or (src.timeline.duration if src else 0) or 0)
        picked = ctx.rendition
        if picked and picked.url and (not picked.vcodec or picked.vcodec in ("avc", "hevc")) and picked.url != yt["video"]:
            yt["video"] = picked.url
            yt["height"] = picked.height or yt.get("height")
        elif (yt.get("v") or {}).get("vcodec", "").startswith("av01") and raw_yt.get("v_avc"):
            va = raw_yt["v_avc"]
            if va.get("url"):
                yt["video"] = va["url"]
                yt["height"] = va.get("height") or yt.get("height")
        return yt

    if not src or not src.renditions:
        return None
    compat = [r for r in src.renditions if r.url and r.audio_url and (not r.vcodec or r.vcodec in ("avc", "hevc"))]
    if not compat:
        return None
    picked = ctx.rendition if (ctx.rendition in compat) else (
        next((r for r in compat if ctx.target and r.url == ctx.target), None) or compat[0]
    )
    return {
        "video": picked.url,
        "audio": picked.audio_url,
        "ua": ua,
        "height": picked.height,
        "duration": float(src.timeline.duration or 0),
        "acodec": picked.acodec,
    }


class RemuxHls(Strategy):
    id = "remux-hls"
    label = "Remux to HLS (ffmpeg)"
    requests = "reads-ahead"

    def accepts(self, src, caps):
        if src is not None:
            if not src.is_vod:
                return False, "remux-hls serves VOD sources only"
            if src.protocol != "dash" or not src.separate_audio:
                return False, "needs separate video and audio files (a DASH source)"
            if src.vcodecs and not (src.vcodecs & {"avc", "hevc"}):
                return False, "remux-hls requires H.264/HEVC video for MPEG-TS"
        if not caps.can_hls:
            return False, "receiver doesn't play HLS"
        if not _ffmpeg_bin():
            return False, "ffmpeg isn't installed"
        return True, "ffmpeg muxes video + audio into HLS"

    def provides(self, src):
        return Provides(seek="vod", quality_switch="recast")

    def start(self, ctx):
        yt = _resolve_yt_for_remux(ctx)
        if not yt:
            log(f"{self.id}: no video/audio format pair to remux")
            return None
        page_url = ctx.extras.get("page_url", "")
        try:
            start_at = float(getattr(ctx.args, "start_at", -1.0) or -1.0)
        except (TypeError, ValueError):
            start_at = -1.0
        pipeline = MediaPipeline(name="youtube")
        rf = pipeline.create_temp_dir()
        if start_at > 0:
            proc = _start_youtube_remux(yt, rf, pipeline=pipeline, start_at=start_at)
        else:
            proc = _start_youtube_remux(yt, rf, pipeline=pipeline)
        if not proc:
            pipeline.close()
            return None
        log(f"media: youtube VOD -> ffmpeg HLS remux ({yt.get('height')}p"
            + (f", starting at {int(start_at)}s" if start_at > 0 else "") + ")")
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
                            extra={"yt_ff": proc, "yt_dir": rf, "seek_via": "recast",
                                   "t_offset": start_at if start_at > 0 else 0.0})
