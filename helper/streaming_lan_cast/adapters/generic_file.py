"""Generic Direct File Adapter: serves MP4, WebM, and other video files directly via HTTP 206 byte ranges."""

import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request

from ..config import NO_WINDOW
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import ThreadingHTTPServer, _make_dir_server, make_file_vod_handler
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


def _start_file_remux(url, hdr_map, tmpdir):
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
            tmpdir = tempfile.mkdtemp(prefix="slc-file-")
            proc = _start_file_remux(source_url, hmap, tmpdir)
            if proc:
                log("media: progressive MP4 moov atom is at end; remuxing to HLS on the fly")
                ready = False
                for _ in range(30):
                    if os.path.exists(os.path.join(tmpdir, "index.m3u8")):
                        ready = True
                        break
                    time.sleep(0.2)
                if ready:
                    cleanups.append(lambda d=tmpdir, p=proc: (p.terminate(), shutil.rmtree(d, ignore_errors=True)))
                    local_url = f"http://{ip}:{args.port}/index.m3u8?vod=1"
                    mime = "application/x-mpegurl"
                    meta = didl_vod(local_url, title, mime)
                    handler = _make_dir_server(tmpdir, tv=tv)
                    httpd = ThreadingHTTPServer((ip, args.port), handler)
                    threading.Thread(target=httpd.serve_forever, daemon=True).start()
                    return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                                        meta=meta, httpd=httpd, cleanups=cleanups)

        # Standard direct file proxy via HTTP 206 byte ranges
        mime = f"video/{ext}"
        local_url = f"http://{ip}:{args.port}/video.{ext}"
        meta = didl_vod(local_url, title, mime)
        handler = make_file_vod_handler(source_url, hmap, tv=tv, mime=mime)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand direct file HTTP proxy at {local_url} ({mime})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                            meta=meta, httpd=httpd, cleanups=cleanups)
