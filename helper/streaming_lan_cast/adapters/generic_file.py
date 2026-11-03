"""Generic Direct File Adapter: serves MP4, WebM, and other video files directly via HTTP 206 byte ranges."""

import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request

from ..config import NO_WINDOW
from ..core.pipeline import MediaPipeline
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import (
    ThreadingHTTPServer,
    _make_dir_server,
    bind_server_with_fallback,
    make_file_vod_handler,
)
from ..utils import _ffmpeg_bin, _PDEATHSIG, log
from .base import BaseSourceAdapter


def _mp4_moov_at_end(url, hdr_map):
    """True if a progressive MP4 keeps its moov after mdat (not fast-start): a Cast receiver never
    reaches the index and sits in 'loading', so the file has to be remuxed to play. False for a
    fast-start MP4 (moov first), a fragmented MP4 (moof, which streams fine), and on any probe
    failure, where casting the file directly is still worth a try."""
    hdrs = {"Range": "bytes=0-262143"}
    hdrs.update(hdr_map)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=12) as r:
            head = r.read(262144)
    except Exception as e:
        log(f"cast: fast-start probe failed: {type(e).__name__}: {str(e)[:60]}")
        return False
    off = 0
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if typ == b"moov":
            return False
        if typ in (b"mdat", b"moof"):
            return typ == b"mdat"
        if size <= 0:
            break
        off += size
    return False


def _start_file_remux(url, hdr_map, tmpdir, pipeline=None):
    """Remux a direct media file a Cast device can't start (e.g. a progressive MP4 with its moov at
    the end) into a growing MPEG-TS HLS playlist in tmpdir: video copied (no re-encode), audio -> AAC.
    The event playlist plays while ffmpeg runs and gains #EXT-X-ENDLIST (fully seekable) when it
    finishes. Returns the ffmpeg Popen, or None if ffmpeg isn't installed. Killed with the helper."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    pre = []
    ua = hdr_map.get("User-Agent")
    if ua:
        pre += ["-user_agent", ua]
    extra = "".join(f"{k}: {v}\r\n" for k, v in hdr_map.items() if k.lower() != "user-agent")
    if extra:
        pre += ["-headers", extra]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", url,
           "-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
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


class GenericFileAdapter(BaseSourceAdapter):
    """Universal adapter for direct video files (MP4, WebM, MKV, MOV)."""

    def can_handle(self, args, target: str, hmap: dict) -> bool:
        if getattr(args, "src_kind", "") == "file":
            return True
        source_url = args.media_url or args.url or ""
        u = source_url.split("?")[0].lower()
        if u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
            return True
        if args.media_url:
            from ..core.engine import _classify_source
            k, _, _, _ = _classify_source(source_url, hmap)
            return k == "file"
        return False

    def prepare(self, args, ip: str, caps, tv: str, hmap: dict, cleanups: list):
        source_url = args.media_url or args.url or ""
        u_ext = source_url.split("?")[0].lower()
        ext = "webm" if u_ext.endswith(".webm") else "mp4"
        title = args.title or args.url or source_url

        # Check for non-fast-start MP4 on Cast receivers: remux if moov is at the end
        if ext == "mp4" and not caps.needs_clean_url and _mp4_moov_at_end(source_url, hmap):
            pipeline = MediaPipeline(name="file-remux")
            tmpdir = pipeline.create_temp_dir()
            proc = _start_file_remux(source_url, hmap, tmpdir, pipeline=pipeline)
            if proc:
                log("media: progressive MP4 moov atom is at end; remuxing to HLS on the fly")
                if pipeline.wait_for_file(os.path.join(tmpdir, "index.m3u8"), timeout=6.0):
                    handler = _make_dir_server(tmpdir, tv=tv)
                    httpd, port = bind_server_with_fallback(ip, args.port, handler)
                    args.port = port
                    local_url = f"http://{ip}:{port}/index.m3u8?vod=1"
                    mime = "application/x-mpegurl"
                    meta = didl_vod(local_url, title, mime)
                    threading.Thread(target=httpd.serve_forever, daemon=True).start()
                    return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                                        meta=meta, httpd=httpd, cleanups=cleanups, pipeline=pipeline)
                pipeline.close()

        # Standard direct file proxy via HTTP 206 byte ranges
        mime = f"video/{ext}"
        handler = make_file_vod_handler(source_url, hmap, tv=tv, mime=mime)
        httpd, port = bind_server_with_fallback(ip, args.port, handler)
        args.port = port
        local_url = f"http://{ip}:{port}/video.{ext}"
        meta = didl_vod(local_url, title, mime)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand direct file HTTP proxy at {local_url} ({mime})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                            meta=meta, httpd=httpd, cleanups=cleanups)
                            meta=meta, httpd=httpd, cleanups=cleanups)
