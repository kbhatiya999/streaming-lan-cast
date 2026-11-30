"""file-remux: a progressive MP4 whose moov sits at the end (not fast-start) is remuxed by ffmpeg into
HLS on the fly, since a Cast receiver never reaches the index of such a file and sits in "loading"."""

import os
import subprocess
import threading
import urllib.request

from ..config import NO_WINDOW
from ..core.pipeline import MediaPipeline
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import _make_dir_server, bind_server_with_fallback, media_path
from ..utils import _ffmpeg_bin, _PDEATHSIG, log
from .base import Strategy


def _mp4_moov_at_end(url, hdr_map):
    """True if a progressive MP4 keeps its moov after mdat (not fast-start): a Cast receiver never
    reaches the index and sits in 'loading', so the file has to be remuxed to play. False for a
    fast-start MP4 (moov first), a fragmented MP4 (moof, which streams fine), and on any probe
    failure, where casting the file directly is still worth a try."""
    from ..core.pacer import NullPacer
    from ..servers.fetch import FetchClient
    client = FetchClient(NullPacer(), default_headers=hdr_map)
    try:
        head = client.fetch_bytes(url, headers={"Range": "bytes=0-262143"}, timeout=12, max_bytes=262144)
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


class FileRemux(Strategy):
    id = "file-remux"
    label = "Remux a non-fast-start MP4"
    requests = "reads-ahead"

    def accepts(self, src, caps):
        if src is not None and src.protocol != "file":
            return False, "needs a progressive file"
        if caps.needs_clean_url:
            return False, "receiver needs a clean URL (the remux is served as ?vod=1 HLS)"
        if src is not None and src.renditions and src.renditions[0].container not in ("", "mp4"):
            return False, "only MP4 keeps its index (moov) at the end"
        return True, "only when the MP4's moov is at the end"

    def start(self, ctx):
        if not _mp4_moov_at_end(ctx.target, ctx.hmap):
            log("media: the MP4 is fast-start (moov first); no remux needed")
            return None
        pipeline = MediaPipeline(name="file-remux")
        tmpdir = pipeline.create_temp_dir()
        proc = _start_file_remux(ctx.target, ctx.hmap, tmpdir, pipeline=pipeline)
        if not proc:
            pipeline.close()
            return None
        log("media: progressive MP4 moov atom is at end; remuxing to HLS on the fly")
        if not pipeline.wait_for_file(os.path.join(tmpdir, "index.m3u8"), timeout=6.0):
            pipeline.close()
            return None
        handler = _make_dir_server(tmpdir, tv=ctx.tv)
        httpd, port = bind_server_with_fallback(ctx.ip, ctx.args.port, handler)
        ctx.args.port = port
        path = media_path(getattr(ctx.args, "url", ""), ctx.title, "m3u8", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{path}?vod=1"
        mime = "application/x-mpegurl"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return MediaSession(local_url=local_url, mime_type=mime, title=ctx.title, is_vod=True,
                            meta=didl_vod(local_url, ctx.title, mime), httpd=httpd, cleanups=ctx.cleanups,
                            pipeline=pipeline)
