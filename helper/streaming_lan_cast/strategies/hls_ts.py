"""hls-ts: an HLS source repackaged into one continuous MPEG-TS stream for a DLNA renderer whose own HLS
player doesn't work (4XVR on the Quest: it loads the playlist and 3 segments, then sits PLAYING at 0:00).

The HLS is read through our own reverse proxy (sniffed headers, AES-128 key, disguised segments, the
browser-fingerprint retry), bound to 127.0.0.1 so only this machine reaches it. ffmpeg copies it (no
re-encode: it decrypts AES-128 and remuxes) into MPEG-TS, served on the LAN as one live-style stream.
Measured 2026-11-07: hanime.tv (AES-128 HLS, .html segments) plays on the Quest this way.

Seeking: the stream itself can't be moved through (the renderer gets a live-style TS). A seek re-casts
at the new time instead: the session declares seek_via="recast", the control server turns /rewind?seek=1
into a re-cast with start_at, and ffmpeg starts there (-ss). The renderer's position counts from 0 at
each start, so the session also carries t_offset, which the DLNA monitor adds to it.
"""

import http.server
import logging
import re
import subprocess
import threading
import time

from ..config import DLNA_LIVE_CF, DLNA_VOD_CF, MIME, NO_WINDOW
from ..core.session import MediaSession
from ..drivers.dlna import didl, didl_vod
from ..media.renditions import bounded_request
from ..servers import bind_server_with_fallback, make_hls_proxy, media_path
from ..utils import _ffmpeg_bin, log
from .base import Provides, Strategy

TS_MIME = "video/mp2t"   # the HTTP Content-Type; the DIDL says video/mpeg (config.MIME), as live-pipe's does


def ffmpeg_cmd(ff, playlist_url, start_at=0.0, copyts=False):
    """The ffmpeg command: read the (local, already authenticated) playlist, copy into MPEG-TS on stdout.
    No headers in argv: the local proxy adds them."""
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin",
           # segments disguised as .html/.jpg etc.: ffmpeg's HLS demuxer refuses unknown extensions by default
           "-allowed_extensions", "ALL", "-allowed_segment_extensions", "ALL", "-extension_picky", "0"]
    if start_at and start_at > 0:
        cmd += ["-ss", f"{float(start_at):.3f}"]
    if copyts:
        # byte mode: every piece keeps the source's own timestamps, so a renderer that reads the start
        # and the end of the "file" works out the real length (without it a piece from 2211 s starts at 0)
        cmd += ["-copyts"]
    cmd += ["-i", playlist_url, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0", "pipe:1"]
    return cmd


class _Run:
    """One ffmpeg copy started at a byte offset (and the matching time), with its recent output kept,
    so a renderer that reads on from where it stopped (4XVR reads the head, checks the end, then asks to
    continue at byte 4194304) gets the same bytes, not a new copy whose start only approximates them."""

    KEEP = 48 * 1024 * 1024        # output kept per run (about 3 min at 2 Mbit/s)
    AHEAD = 32 * 1024 * 1024       # the producer runs at most this far past the slowest reader

    def __init__(self, base, t, proc):
        self.base, self.t, self.proc = base, t, proc
        self.buf = bytearray()
        self.done = False
        self.readers = {}              # reader id -> next offset it wants
        self.idle_since = time.monotonic()
        self.cv = threading.Condition()
        threading.Thread(target=self._produce, daemon=True).start()

    @property
    def end(self):
        return self.base + len(self.buf)

    def _produce(self):
        try:
            while True:
                with self.cv:
                    while not self.done and self.readers and \
                            self.end - min(self.readers.values()) > self.AHEAD:
                        self.cv.wait(1.0)
                    if self.done:
                        return
                chunk = self.proc.stdout.read(188 * 350)
                with self.cv:
                    if not chunk:
                        self.done = True
                        self.cv.notify_all()
                        return
                    self.buf += chunk
                    drop = len(self.buf) - self.KEEP
                    if drop > 0:
                        del self.buf[:drop]
                        self.base += drop
                    self.cv.notify_all()
        except Exception:
            with self.cv:
                self.done = True
                self.cv.notify_all()

    def covers(self, off):
        """True when off is already kept, or close enough ahead that this run reaches it soon."""
        with self.cv:
            return not (self.done and off >= self.end) and self.base <= off <= self.end + 4 * 1024 * 1024

    def read(self, rid, off, n, timeout=30.0):
        """Up to n bytes from off (waits for the producer); b"" at the end; None when off has been
        dropped from the buffer or nothing arrived in time."""
        deadline = time.monotonic() + timeout
        with self.cv:
            self.readers[rid] = off
            self.cv.notify_all()
            while off >= self.end and not self.done:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cv.wait(min(left, 1.0))
            if off < self.base:
                return None
            if off >= self.end:
                return b""
            return bytes(self.buf[off - self.base: off - self.base + n])

    def leave(self, rid):
        with self.cv:
            self.readers.pop(rid, None)
            if not self.readers:
                self.idle_since = time.monotonic()
            self.cv.notify_all()

    def kill(self):
        with self.cv:
            self.done = True
            self.cv.notify_all()
        try:
            self.proc.kill()
        except Exception:
            pass


def make_ts_handler(playlist_url, tv, start_at=0.0, duration=0.0, bandwidth=0, pacer=None):
    """Only the cast target and this machine are served.

    Byte mode (a finished video with a known duration and bandwidth, starting from 0): the stream is
    offered as a file of an estimated size (duration x bandwidth). A request that continues where a
    running copy is (or will shortly be) is served from that copy, byte for byte. A request elsewhere (a
    seek, or 4XVR reading the end to learn the length) starts a new copy at the matching time
    (offset / size x duration) with the source's own timestamps (-copyts), so the renderer sees real
    times and works out the real length. Copies don't kill each other; idle ones end after IDLE_S.

    Without byte mode: one live-style stream, a new request replaces the previous one, and seeking
    re-casts at the new time (seek_via="recast")."""
    ff_bin = _ffmpeg_bin()
    lock = threading.Lock()
    procs = []                                  # live-style mode: running ffmpeg
    runs = []                                   # byte mode: _Run copies, oldest first
    MAX_RUNS, IDLE_S = 3, 20.0
    seq = {"n": 0}
    # Byte mode whatever the start time: the "file" is always the whole video from 0, and a start time
    # (a resume point) is a DLNA seek after Play, which the renderer turns into a byte range we answer
    # from the matching time. Re-casting at the start time instead put 4XVR back on a live-style stream
    # it can't play.
    size = int(duration * bandwidth / 8 * 1.05) if (duration > 0 and bandwidth > 0) else 0
    if size:
        start_at = 0.0
    if size:
        log(f"hls-ts: byte mode: offered as ~{size / 1e6:.0f} MB for {duration:.0f}s "
            f"({bandwidth / 1e6:.1f} Mbit/s declared); reads that continue a copy are served from it, "
            f"other byte offsets start a copy at the matching time")

    def _range(hdr):
        m = re.match(r"bytes=(\d*)-(\d*)", hdr or "")
        if not m or not m.group(1):
            return None, False
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else size - 1
        return (a, min(b, size - 1)), bool(m.group(2))

    def _run_for(off, bounded, span, fresh_only=False):
        """The copy that serves offset off: a running one that covers it, else a new one."""
        with lock:
            now = time.monotonic()
            for r in list(runs):
                # a finished copy still holds its output (the end of the video): keep it while recent
                if not r.readers and now - r.idle_since > IDLE_S:
                    r.kill()
                    runs.remove(r)
            for r in reversed(runs):
                if not fresh_only and r.covers(off):
                    return r, False
            t = off / size * duration if off > 0 else 0.0
            if pacer is not None and t > 0:
                if bounded and span <= 30:
                    # a short, bounded read far ahead (4XVR reads the end to learn the length): let it
                    # through the pacer instead of making the renderer wait and retry
                    pacer.allow(max(0.0, t - 10), t + span + 15)
                elif getattr(pacer, "clock", None) is not None:
                    pacer.clock.seek(t)             # an open-ended read from t: the renderer seeked there
            while len(runs) >= MAX_RUNS:
                idle = [r for r in runs if not r.readers]
                victim = idle[0] if idle else runs[0]
                log("hls-ts: too many copies; ending the oldest idle one", logging.DEBUG)
                victim.kill()
                runs.remove(victim)
            proc = subprocess.Popen(ffmpeg_cmd(ff_bin, playlist_url, t, copyts=True),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
            r = _Run(off, t, proc)
            runs.append(r)
            return r, True

    class TsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")

        def _headers(self, rng=None):
            if size and rng is not None:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {rng[0]}-{rng[1]}/{size}")
                self.send_header("Content-Length", str(rng[1] - rng[0] + 1))
            else:
                self.send_response(200)
                if size:
                    self.send_header("Content-Length", str(size))
            self.send_header("Content-Type", TS_MIME)
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF if size else DLNA_LIVE_CF)
            self.send_header("Accept-Ranges", "bytes" if size else "none")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_HEAD(self):
            if self._foreign():
                self.send_error(403); return
            self._headers()

        def do_GET(self):
            if self._foreign():
                log(f"hls-ts: refused {self.client_address[0]} (not cast target {tv})")
                self.send_error(403); return
            if size:
                return self._get_bytes()
            self._get_live()

        def _get_bytes(self):
            rng, bounded = _range(self.headers.get("Range"))
            a, b = rng if rng is not None else (0, size - 1)
            if a >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            span = (b - a + 1) / size * duration
            run, fresh = _run_for(a, bounded, span)
            with lock:
                seq["n"] += 1
                rid = seq["n"]
            log(f"hls-ts: renderer read ({self.client_address[0]}, range={self.headers.get('Range')}): "
                + (f"new copy at {run.t:.0f}s" if fresh else f"continues the copy from {run.t:.0f}s"))
            self._headers(rng)
            off, sent, t0 = a, 0, time.monotonic()
            try:
                while off <= b:
                    data = run.read(rid, off, min(65536, b - off + 1))
                    if not data and sent == 0 and not fresh:
                        # the copy ended (or dropped these bytes) before reaching off: start one there
                        run.leave(rid)
                        run, fresh = _run_for(off, bounded, span, fresh_only=True)
                        log(f"hls-ts: the copy didn't reach byte {off}; new copy at {run.t:.0f}s", logging.DEBUG)
                        continue
                    if not data:
                        break
                    self.wfile.write(data)
                    off += len(data)
                    sent += len(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                run.leave(rid)
                tail = ""
                if run.done and run.proc.poll() is not None and sent < 200_000:
                    try:
                        err = run.proc.stderr.read() or b""
                        tail = " | ".join(ln.strip() for ln in err.decode("utf-8", "replace").splitlines()[-3:])[-240:]
                    except Exception:
                        pass
                log(f"hls-ts: read ended after {max(0.1, time.monotonic() - t0):.0f}s, {sent // 1024}KB sent "
                    f"(bytes {a}-{off - 1}, copy from {run.t:.0f}s)" + (f"; ffmpeg: {tail}" if tail else ""),
                    logging.WARNING if (sent < 200_000 and tail) else logging.INFO)

        def _get_live(self):
            log(f"hls-ts: renderer connected ({self.client_address[0]}, range={self.headers.get('Range')}); "
                f"starting ffmpeg copy" + (f" at {start_at:.0f}s" if start_at > 0 else ""))
            cmd = ffmpeg_cmd(ff_bin, playlist_url, start_at)
            with lock:
                for old in procs:
                    if old.poll() is None:
                        log("hls-ts: a new request replaces the previous stream", logging.DEBUG)
                        try:
                            old.kill()
                        except Exception:
                            pass
                procs[:] = []
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        creationflags=NO_WINDOW)
                procs.append(proc)
            self._headers()
            sent, t0 = 0, time.monotonic()
            try:
                while True:
                    chunk = proc.stdout.read(188 * 350)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                try:
                    proc.kill()
                except Exception:
                    pass
                err = b""
                try:
                    err = proc.stderr.read() or b""
                except Exception:
                    pass
                tail = " | ".join(ln.strip() for ln in err.decode("utf-8", "replace").splitlines()[-3:])[-240:]
                secs = max(0.1, time.monotonic() - t0)
                log(f"hls-ts: stream ended after {secs:.0f}s, {sent // 1024}KB sent"
                    + (f"; ffmpeg: {tail}" if tail else ""),
                    logging.WARNING if (sent < 200_000 and tail) else logging.INFO)

    def stop():
        with lock:
            for p in procs:
                if p.poll() is None:
                    try:
                        p.kill()
                    except Exception:
                        pass
            for r in runs:
                r.kill()

    return TsHandler, stop


class HlsTs(Strategy):
    id = "hls-ts"
    label = "HLS as a TS stream (ffmpeg copy)"
    requests = "player"
    params = []

    def accepts(self, src, caps):
        if getattr(caps, "transport", "") != "dlna":
            return False, "for DLNA renderers"
        if src is not None and src.protocol != "hls":
            return False, f"source is {src.protocol}, not HLS"
        if src is not None and any(r.vcodec == "av1" for r in (src.renditions or [])) and \
                all(r.vcodec == "av1" for r in (src.renditions or [])):
            return False, "AV1 doesn't travel in MPEG-TS"
        cannot_take_hls = (getattr(caps, "transport", "") == "dlna" and not getattr(caps, "hls_vod", False)) or not getattr(caps, "can_hls", True)
        if not getattr(caps, "hls_prefer_ts", False) and not cannot_take_hls:
            return False, "renderer plays HLS itself (force to try a TS stream instead)"
        return True, "HLS copied into one TS stream (renderer's HLS player is unreliable)"

    def provides(self, src):
        # a finished video is seekable by re-casting at the new time; a live stream has nothing to seek to
        return Provides(seek="vod" if (src is not None and src.is_vod) else "none")

    def start(self, ctx):
        src, caps, args = ctx.src, ctx.caps, ctx.args
        r = ctx.rendition
        # A muxed media playlist of the chosen quality, when there is one; else the URL the engine chose.
        source_url = r.url if (r is not None and r.url and r.audio != "separate") else ctx.target
        inner = make_hls_proxy(source_url, ctx.hmap, tv="", quality=bounded_request(ctx.quality, caps),
                               fallbacks=ctx.extras.get("fallbacks") or [], caps=caps, pacer=ctx.pacer)
        inner_httpd, _ = bind_server_with_fallback("127.0.0.1", 0, inner)   # 0: any free port
        inner_port = inner_httpd.server_address[1]
        threading.Thread(target=inner_httpd.serve_forever, daemon=True).start()
        playlist = f"http://127.0.0.1:{inner_port}/live.m3u8"
        start_at = float(getattr(args, "start_at", -1) or -1)
        duration = float(src.timeline.duration or 0) if (src is not None and src.is_vod) else 0.0
        bandwidth = int(getattr(r, "bandwidth", 0) or 0) if r is not None else 0
        if not bandwidth and src is not None:
            # a single media playlist (no master): no declared bandwidth. Any estimate works for the
            # byte<->time mapping as long as it's used both ways; the renderer resyncs on TS timestamps.
            bandwidth = max((x.bandwidth or 0) for x in (src.renditions or [])) if src.renditions else 0
            if not bandwidth and duration > 0:
                bandwidth = 4_000_000
        byte_mode = duration > 0 and bandwidth > 0
        handler, stop_ff = make_ts_handler(playlist, ctx.tv, start_at if start_at > 0 else 0.0,
                                           duration=duration, bandwidth=bandwidth, pacer=ctx.pacer)
        httpd, _ = bind_server_with_fallback(ctx.ip, args.port, handler)
        port = httpd.server_address[1]
        args.port = port
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        path = media_path(getattr(ctx.args, "url", ""), ctx.title, "ts", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{path}"

        def _cleanup():
            stop_ff()
            for h in (inner_httpd,):
                try:
                    h.shutdown(); h.server_close()
                except Exception:
                    pass
        ctx.cleanups.append(_cleanup)
        log(f"media: HLS -> TS stream at {local_url} (ffmpeg copy from the local proxy on 127.0.0.1:{inner_port}"
            + (f", starting at {start_at:.0f}s" if start_at > 0 else "") + ")")
        if byte_mode:
            # one seekable "file": the renderer seeks itself (DLNA Seek -> byte ranges), positions are
            # absolute, and a start time is the resume seek after Play (drivers/dlna.py)
            return MediaSession(local_url=local_url, mime_type=MIME, title=ctx.title, is_vod=True,
                                duration=duration, meta=didl_vod(local_url, ctx.title, MIME),
                                httpd=httpd, cleanups=ctx.cleanups, watch_policy=caps.watch_policy,
                                extra={"seek_via": "", "t_offset": 0.0})
        return MediaSession(local_url=local_url, mime_type=MIME, title=ctx.title, is_vod=False,
                            duration=float(src.timeline.duration or 0) if src is not None else 0.0,
                            meta=didl(local_url, ctx.title), httpd=httpd, cleanups=ctx.cleanups,
                            watch_policy=caps.watch_policy,
                            extra={"seek_via": "recast" if (src is not None and src.is_vod) else "",
                                   "t_offset": start_at if start_at > 0 else 0.0})
