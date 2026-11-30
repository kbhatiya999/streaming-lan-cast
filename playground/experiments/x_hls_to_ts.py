"""Experiment: x-hls-to-ts

Repackages an HLS source into one continuous MPEG-TS stream for a DLNA renderer
whose own HLS player fails (e.g. 4XVR on Oculus Quest 2).

Reuses the helper's existing HLS proxy on 127.0.0.1 (reusing AES-128 decryption,
.html segment handling, and browser-fingerprint retry on 403), then runs ffmpeg
to copy into MPEG-TS, and serves video/mp2t with DLNA streaming headers on the LAN IP.
"""

import http.server
import logging
import subprocess
import threading
import time
from typing import List, Tuple

from helper.streaming_lan_cast.config import DLNA_LIVE_CF, NO_WINDOW
from helper.streaming_lan_cast.core.session import MediaSession
from helper.streaming_lan_cast.drivers.dlna import didl
from helper.streaming_lan_cast.media.renditions import bounded_request
from helper.streaming_lan_cast.servers import bind_server_with_fallback, make_hls_proxy
from helper.streaming_lan_cast.strategies.base import Provides, Strategy
from helper.streaming_lan_cast.utils import _ffmpeg_bin, log

TS_MIME = "video/mp2t"


def ffmpeg_cmd(ff_bin: str, playlist_url: str, start_at: float = 0.0) -> List[str]:
    """Build the ffmpeg command copying HLS to MPEG-TS on stdout.

    No auth or HTTP headers appear in argv: ffmpeg reads from the local proxy,
    which already attaches all required headers.
    """
    cmd = [
        ff_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-allowed_extensions", "ALL",
        "-allowed_segment_extensions", "ALL",
        "-extension_picky", "0",
    ]
    if start_at and start_at > 0:
        cmd += ["-ss", f"{float(start_at):.3f}"]
    cmd += [
        "-i", playlist_url,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "mpegts",
        "-muxdelay", "0",
        "-muxpreload", "0",
        "pipe:1",
    ]
    return cmd


def make_ts_handler(playlist_url: str, tv: str, start_at: float = 0.0):
    """Serve the ffmpeg stdout as continuous video/mp2t.

    Design choice: Start ffmpeg per GET (HEAD returns headers without spawning ffmpeg).
    Why this was chosen:
    1. DLNA renderers typically issue HEAD before GET; returning headers immediately without
       spawning ffmpeg avoids wasted CPU, pipe buffers, or demuxer desync.
    2. If a renderer reconnects, killing the previous ffmpeg and starting a fresh copy from
       the local playlist avoids stale buffer underruns.
    3. Simpler and more reliable than maintaining a ring buffer for an unseekable live stream.
    """
    ff_bin = _ffmpeg_bin()
    cur = {"proc": None}
    lock = threading.Lock()

    class TsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _foreign(self):
            # Allow target TV, loopback, or any if tv is empty (headless)
            if not tv or tv in ("127.0.0.1", "localhost"):
                return False
            return self.client_address[0] not in (tv, "127.0.0.1")

        def _headers(self):
            self.send_response(200)
            self.send_header("Content-Type", TS_MIME)
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_LIVE_CF)
            self.send_header("Accept-Ranges", "none")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_HEAD(self):
            if self._foreign():
                self.send_error(403)
                return
            self._headers()

        def do_GET(self):
            if self._foreign():
                log(f"x-hls-to-ts: refused {self.client_address[0]} (not cast target {tv})", logging.WARNING)
                self.send_error(403)
                return

            log(f"x-hls-to-ts: renderer connected ({self.client_address[0]}); starting ffmpeg copy"
                + (f" at {start_at:.0f}s" if start_at > 0 else ""))
            cmd = ffmpeg_cmd(ff_bin, playlist_url, start_at)

            with lock:
                old = cur["proc"]
                if old is not None and old.poll() is None:
                    try:
                        old.kill()
                    except Exception:
                        pass
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=NO_WINDOW,
                )
                cur["proc"] = proc

            self._headers()
            sent = 0
            t0 = time.monotonic()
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
                log(f"x-hls-to-ts: stream ended after {secs:.0f}s, {sent // 1024}KB sent"
                    + (f"; ffmpeg: {tail}" if tail else ""),
                    logging.WARNING if (sent < 200_000 and tail) else logging.INFO)

    def stop():
        with lock:
            p = cur["proc"]
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass

    return TsHandler, stop


class XHlsToTs(Strategy):
    id = "x-hls-to-ts"
    label = "EXPERIMENT: HLS to TS (ffmpeg copy)"
    params = []
    auto = False  # Pinned only, never auto-picked

    def accepts(self, src, caps) -> Tuple[bool, str]:
        if getattr(caps, "transport", "") != "dlna":
            return False, "renderer transport is not dlna"
        if src is not None and getattr(src, "protocol", "") != "hls":
            return False, f"source protocol is {getattr(src, 'protocol', '')}, not hls"
        return True, "HLS copied into one TS stream (x-hls-to-ts experiment)"

    def provides(self, src) -> Provides:
        return Provides(seek="none")

    def start(self, ctx) -> MediaSession:
        caps, args = ctx.caps, ctx.args
        source_url = ctx.target

        # 1. Start helper HLS proxy on 127.0.0.1
        inner = make_hls_proxy(
            source_url,
            ctx.hmap,
            tv="",
            quality=bounded_request(ctx.quality, caps),
            fallbacks=ctx.extras.get("fallbacks") or [],
            caps=caps,
        )
        inner_httpd, _ = bind_server_with_fallback("127.0.0.1", 0, inner)
        inner_port = inner_httpd.server_address[1]
        t_inner = threading.Thread(target=inner_httpd.serve_forever, daemon=True)
        t_inner.start()

        playlist = f"http://127.0.0.1:{inner_port}/live.m3u8"
        start_at = float(getattr(args, "start_at", -1) or -1)
        handler, stop_ff = make_ts_handler(playlist, ctx.tv, start_at if start_at > 0 else 0.0)

        # 2. Start outer TS HTTP server on LAN IP (ctx.ip)
        outer_httpd, outer_port = bind_server_with_fallback(ctx.ip, args.port, handler)
        args.port = outer_port
        t_outer = threading.Thread(target=outer_httpd.serve_forever, daemon=True)
        t_outer.start()

        from helper.streaming_lan_cast.servers import media_path
        mpath = media_path(getattr(args, "url", ""), ctx.title, "ts", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{outer_port}{mpath}"
        meta = didl(local_url, ctx.title)

        def _cleanup():
            stop_ff()
            try:
                outer_httpd.shutdown()
            except Exception:
                pass
            try:
                inner_httpd.shutdown()
            except Exception:
                pass

        session = MediaSession(
            local_url=local_url,
            mime_type=TS_MIME,
            title=ctx.title,
            is_vod=False,
            meta=meta,
            cleanups=[_cleanup],
            strategy=self.id,
        )
        return session


def register(reg: List[Strategy]) -> None:
    """Register x-hls-to-ts into the strategy registry."""
    inst = XHlsToTs()
    reg.insert(0, inst)
    from helper.streaming_lan_cast.strategies import _BY_ID
    _BY_ID[inst.id] = inst
