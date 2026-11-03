"""Continuous live MPEG-TS stream server via Streamlink child subprocess."""

import collections
import http.server
import re
import subprocess
import tempfile
import threading
import time

from ..config import (
    DLNA_LIVE_CF,
    DLNA_VOD_CF,
    MIME,
    NO_WINDOW,
    _PUSH,
)
from ..utils import (
    _redact_url,
    _streamlink_cmd,
    log,
)


class _TsPace:
    """Media seconds an MPEG-TS stream has delivered, read off presentation timestamps."""
    def __init__(self):
        self.buf = b""
        self.clocks = {}

    @property
    def media(self):
        return max((c[1] for c in self.clocks.values()), default=0.0)

    def feed(self, chunk):
        b = self.buf + chunk
        i = 0
        n = len(b)
        while i + 188 <= n:
            if b[i] != 0x47 or (i + 188 < n and b[i + 188] != 0x47):
                i += 1
                continue
            if b[i + 1] & 0x40:
                afc = (b[i + 3] >> 4) & 0x3
                p = i + 4 + (1 + b[i + 4] if afc & 0x2 else 0)
                if afc & 0x1 and p + 14 <= i + 188 and b[p] == 0 and b[p + 1] == 0 and b[p + 2] == 1 \
                        and (b[p + 7] & 0x80) and b[p + 8] >= 5:
                    pts = (((b[p + 9] & 0x0E) << 29) | (b[p + 10] << 22) | ((b[p + 11] & 0xFE) << 14)
                           | (b[p + 12] << 7) | (b[p + 13] >> 1)) / 90000.0
                    pid = ((b[i + 1] & 0x1F) << 8) | b[i + 2]
                    c = self.clocks.get(pid)
                    if c is None:
                        self.clocks[pid] = [pts, 0.0]
                    elif pts > c[0]:
                        if pts - c[0] < 30:
                            c[1] += pts - c[0]
                        c[0] = pts
                    elif c[0] - pts > 2:
                        c[0] = pts
            i += 188
        self.buf = b[i:]


def make_handler(target, quality, sl_flags, extra_sl=(), tv="", hold=0.0, hold_ref=None, remux=""):
    def _hold():
        return hold_ref[0] if hold_ref is not None else hold

    class LiveHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _send_live_headers(self):
            self.send_response(200)
            self.send_header("Content-Type", MIME)
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_LIVE_CF)
            self.send_header("Accept-Ranges", "none")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()

        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")

        def do_HEAD(self):
            if self._foreign():
                self.send_error(403)
                return
            self._send_live_headers()

        def do_GET(self):
            if self._foreign():
                log(f"proxy: refused {self.client_address[0]} (not cast target {tv})")
                self.send_error(403)
                return
            log(f"TV connected ({self.client_address[0]}) -> streamlink target: {_redact_url(target)} "
                f"(continuous live, hold={_hold():.0f}s)")
            self._send_live_headers()
            Q = collections.deque()
            qlock = threading.Lock()
            done = threading.Event()
            MAXQ = 64 * 1024 * 1024
            state = {"grand": 0, "gen": 0, "reader_bytes": 0}
            cmd = _streamlink_cmd(*sl_flags, *extra_sl, "--stdout", "--", target, quality)

            def reader():
                duds = 0
                while not done.is_set():
                    state["gen"] += 1
                    errf = tempfile.TemporaryFile()
                    ff = None
                    try:
                        sl = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, creationflags=NO_WINDOW)
                        if remux:
                            ff = subprocess.Popen([remux, "-v", "error", "-nostdin",
                                                   "-probesize", "1000000", "-analyzeduration", "1000000",
                                                   "-i", "pipe:0", "-c", "copy", "-f", "mpegts",
                                                   "-muxdelay", "0", "-muxpreload", "0",
                                                   "-flush_packets", "1", "pipe:1"],
                                                  stdin=sl.stdout, stdout=subprocess.PIPE, stderr=errf,
                                                  creationflags=NO_WINDOW)
                            sl.stdout.close()
                    except Exception as e:
                        log(f"proxy: streamlink spawn failed: {type(e).__name__}: {str(e)[:80]}")
                        break
                    out = ff.stdout if ff else sl.stdout
                    seg = 0
                    _run_t0 = time.monotonic()
                    pace, _checked, _warned = _TsPace(), 0.0, 0.0
                    try:
                        while not done.is_set():
                            chunk = out.read(188 * 350)
                            if not chunk:
                                break
                            with qlock:
                                Q.append((time.monotonic(), chunk))
                                state["reader_bytes"] += len(chunk)
                                while Q and state["reader_bytes"] > MAXQ:
                                    state["reader_bytes"] -= len(Q.popleft()[1])
                            seg += len(chunk)
                            pace.feed(chunk)
                            _PUSH["media"] = pace.media
                            _PUSH["queued"] = state["reader_bytes"]
                            now = time.monotonic()
                            ran = now - _run_t0
                            if ran >= 15 and now - _checked >= 5:
                                _checked = now
                                lag = ran - pace.media
                                if now - state.get("paced", 0.0) >= 60:
                                    state["paced"] = now
                                    log(f"proxy: run {state['gen']} delivered {pace.media:.0f}s of media in "
                                        f"{ran:.0f}s ({seg * 8 / ran / 1e6:.1f} Mbit/s)")
                                if lag > 6 and pace.media > 0 and now - _warned >= 30:
                                    _warned = now
                                    log(f"proxy: the source is starving the player: {pace.media:.0f}s of "
                                        f"media in {ran:.0f}s ({seg * 8 / ran / 1e6:.1f} Mbit/s)")
                    finally:
                        for proc in (sl, ff):
                            if proc is None:
                                continue
                            try:
                                proc.terminate()
                                try:
                                    proc.wait(timeout=2)
                                except subprocess.TimeoutExpired:
                                    proc.kill(); proc.wait()
                            except Exception:
                                pass
                        try:
                            out.close()
                        except Exception:
                            pass
                        if seg < 100000 or not done.is_set():
                            try:
                                errf.seek(0)
                                err = errf.read().decode("utf-8", "replace").strip()
                                tail = " | ".join(ln.strip() for ln in err.splitlines()[-3:])[-240:]
                                secs = max(0.1, time.monotonic() - _run_t0)
                                log(f"proxy: streamlink run {state['gen']} ended on its own after {secs:.0f}s, "
                                    f"{seg // 1024}KB ({seg * 8 / secs / 1e6:.1f} Mbit/s) {tail}")
                            except Exception:
                                pass
                        try:
                            errf.close()
                        except Exception:
                            pass
                    if done.is_set():
                        break
                    duds = duds + 1 if seg < 100000 else 0
                    if duds >= 40:
                        log("proxy: source not delivering; ending stream")
                        break
                    time.sleep(0.25 if duds else 0.05)
                done.set()

            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            _PUSH.update(sent=0, media=0.0, queued=0, since=time.monotonic())
            told = time.monotonic()
            try:
                while True:
                    cutoff = time.monotonic() - _hold()
                    out = []
                    with qlock:
                        while Q and (Q[0][0] <= cutoff or done.is_set()):
                            c = Q.popleft()[1]
                            state["reader_bytes"] -= len(c)
                            out.append(c)
                            if len(out) >= 64:
                                break
                    if out:
                        for c in out:
                            self.wfile.write(c)
                            state["grand"] += len(c)
                        _PUSH["sent"] = state["grand"]
                    if time.monotonic() - told >= 60:
                        told = time.monotonic()
                        el = told - _PUSH["since"]
                        log(f"proxy: television took {state['grand'] // 1024}KB in {el:.0f}s "
                            f"({state['grand'] * 8 / max(1.0, el) / 1e6:.1f} Mbit/s); source delivered "
                            f"{_PUSH['media']:.0f}s of media; {state['reader_bytes'] // 1024}KB waiting")
                    elif done.is_set():
                        break
                    else:
                        time.sleep(0.03)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                done.set()
            log(f"proxy: stream ended (sent {state['grand']} bytes over {state['gen']} streamlink runs)")

    return LiveHandler


class VodSpool:
    """An on-demand source pulled once into a local file for seekable byte-range streaming."""
    def __init__(self, cmd, path, remux=""):
        self.path = path
        self.size = 0
        self.done = False
        self.mime = ""
        self.cv = threading.Condition()
        threading.Thread(target=self._fill, args=(cmd, remux), daemon=True).start()

    def _fill(self, cmd, remux):
        errf = tempfile.TemporaryFile()
        procs = []
        try:
            sl = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, creationflags=NO_WINDOW)
            procs.append(sl)
            out = sl.stdout
            if remux:
                ff = subprocess.Popen([remux, "-v", "error", "-nostdin", "-i", "pipe:0", "-c", "copy",
                                       "-f", "mpegts", "pipe:1"],
                                      stdin=sl.stdout, stdout=subprocess.PIPE, stderr=errf,
                                      creationflags=NO_WINDOW)
                sl.stdout.close()
                procs.append(ff)
                out = ff.stdout
            with open(self.path, "wb") as f:
                while True:
                    chunk = out.read(188 * 350)
                    if not chunk:
                        break
                    f.write(chunk)
                    f.flush()
                    with self.cv:
                        if not self.mime:
                            self.mime = MIME if chunk[:1] == b"\x47" else "video/mp4"
                        self.size += len(chunk)
                        self.cv.notify_all()
        except Exception as e:
            log(f"vod: pulling the source failed: {type(e).__name__}: {str(e)[:80]}")
        finally:
            for proc in procs:
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
            with self.cv:
                self.done = True
                self.cv.notify_all()
            if self.size:
                log(f"vod: source pulled in full ({self.size // 1024}KB) into {self.path}")
            else:
                errf.seek(0)
                tail = " | ".join(ln.strip() for ln in errf.read().decode("utf-8", "replace").splitlines()[-3:])
                log(f"vod: the source delivered nothing: {tail[-240:]}")
            errf.close()

    def wait_past(self, pos, timeout=None):
        with self.cv:
            self.cv.wait_for(lambda: self.size > pos or self.done, timeout)
            return self.size > pos


def make_vod_handler(spool, tv=""):
    seen = {"n": 0}

    class VodHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")

        def _head(self, code, extra):
            self.send_response(code)
            self.send_header("Content-Type", spool.mime or MIME)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
            for k, v in extra:
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()

        def do_HEAD(self):
            self._serve(head=True)

        def do_GET(self):
            self._serve(head=False)

        def _serve(self, head):
            if self._foreign():
                self.send_error(403)
                return
            if not spool.wait_past(0, timeout=60):
                self.send_error(503)
                return
            m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
            if seen["n"] < 40:
                seen["n"] += 1
                log(f"vod: {self.command} {self.headers.get('Range') or 'whole file'} "
                    f"({spool.size // 1024}KB on disk{', complete' if spool.done else ''})")
            try:
                if not (m and (m.group(1) or m.group(2))) or (m.group(1) == "0" and not spool.done):
                    with spool.cv:
                        whole = spool.done
                        size = spool.size
                    self._head(200, [("Content-Length", str(size))] if whole else [])
                    if not head:
                        self._send_from(0, None)
                    return
                a, b = m.group(1), m.group(2)
                needed = (int(b) + 1) if b else float("inf")
                spool.wait_past(needed, timeout=10)
                size = spool.size
                if not a:
                    a, b = str(max(0, size - int(b))), ""
                start = int(a)
                if start >= size:
                    self._head(416, [("Content-Range", f"bytes */{size}"), ("Content-Length", "0")])
                    return
                end = min(int(b) if b else size - 1, size - 1)
                self._head(206, [("Content-Range", f"bytes {start}-{end}/{size}"),
                                 ("Content-Length", str(end - start + 1))])
                if not head:
                    self._send_from(start, end)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_from(self, pos, end):
            with open(spool.path, "rb") as f:
                f.seek(pos)
                while end is None or pos <= end:
                    if not spool.wait_past(pos) and end is None:
                        return
                    want = 65536 if end is None else min(65536, end - pos + 1)
                    chunk = f.read(want)
                    if not chunk:
                        continue
                    self.wfile.write(chunk)
                    pos += len(chunk)

    return VodHandler
