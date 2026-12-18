"""Loopback screen/tab ingest hub and live HLS / MPEG-TS streaming servers."""

import collections
import http.server
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Dict, Iterator, List, Optional, Tuple

from ..config import DLNA_LIVE_CF, MIME, _PROXY_STATS
from ..core.pipeline import MediaPipeline
from ..utils import _ffmpeg_bin, log
from .base import bind_server_with_fallback
from .dir_server import _make_dir_server

_ENCODER_CACHE: Dict[str, str] = {}
_ENCODER_LOCK = threading.Lock()


class ScreenSession:
    """Thread-safe container chunk queue for one active browser capture session.

    Preserves Chunk #0 (the container initialization segment: WebM EBML+Tracks
    or fragmented MP4 moov) separately so the worker's ffmpeg process receives a
    valid stream header even if it attaches shortly after capture starts.
    """

    def __init__(
        self,
        sid: str,
        *,
        title: str = "Tab / Screen Cast",
        width: int = 0,
        height: int = 0,
        fps: int = 30,
        mime_type: str = "video/webm",
        max_queue_chunks: int = 64,
        max_queue_bytes: int = 32 * 1024 * 1024,
    ) -> None:
        self.sid = sid
        self.title = title or "Tab / Screen Cast"
        self.width = int(width or 0)
        self.height = int(height or 0)
        self.fps = max(15, min(60, int(fps or 30)))
        self.mime_type = mime_type or "video/webm"
        self.max_queue_chunks = max_queue_chunks
        self.max_queue_bytes = max_queue_bytes

        now = time.monotonic()
        self.created_at = now
        self.last_chunk_at = now
        self.closed_at: float = 0.0

        self.init_chunk: Optional[bytes] = None
        self._chunks: collections.deque = collections.deque()
        self._chunk_index: List[Tuple[int, int, int]] = []
        self._next_seq: int = 0
        self._queued_bytes: int = 0
        self.bytes_received: int = 0
        self.closed: bool = False
        self.error: str = ""
        self._pull_readers: int = 0
        self.pull_connected: bool = False
        self._cond = threading.Condition()

        ext = ".mp4" if "mp4" in self.mime_type.lower() else ".webm"
        self.recording_path: Optional[str] = None
        self._rec_file = None
        try:
            rec_dir = os.path.join(os.path.expanduser("~"), ".local", "share", "streaming-lan-cast", "recordings")
            os.makedirs(rec_dir, exist_ok=True)
            rec_path = os.path.join(rec_dir, f"slc_rec_{sid}{ext}")
            self._rec_file = open(rec_path, "wb")
            self.recording_path = rec_path
        except OSError:
            self.recording_path = None
            self._rec_file = None

    def push(self, data: bytes) -> bool:
        """Append a recorded media chunk; returns False if session is closed."""
        if not data:
            return not self.closed
        with self._cond:
            if self.closed:
                return False
            if self.init_chunk is None:
                self.init_chunk = data
            if self._rec_file is not None:
                try:
                    self._rec_file.write(data)
                    self._rec_file.flush()
                except OSError:
                    pass
            seq = self._next_seq
            self._chunk_index.append((seq, self.bytes_received, len(data)))
            self._chunks.append((seq, data))
            self._next_seq += 1
            self.bytes_received += len(data)
            self._queued_bytes += len(data)
            self.last_chunk_at = time.monotonic()

            while len(self._chunks) > 1 and (
                self._queued_bytes > self.max_queue_bytes
                or len(self._chunks) > self.max_queue_chunks
            ):
                _, dropped = self._chunks.popleft()
                self._queued_bytes = max(0, self._queued_bytes - len(dropped))

            self._cond.notify_all()
            return True

    def close(self, reason: str = "") -> None:
        """Mark session closed and wake any blocking reader."""
        with self._cond:
            if not self.closed:
                self.closed = True
                self.closed_at = time.monotonic()
            if self._rec_file is not None:
                try:
                    self._rec_file.flush()
                    self._rec_file.close()
                except OSError:
                    pass
                self._rec_file = None
            if reason and not self.error:
                self.error = reason
            self._cond.notify_all()

    def cleanup_recording(self) -> None:
        path = self.recording_path
        if path:
            self.recording_path = None
            try:
                os.unlink(path)
            except OSError:
                pass

    def read_chunks_since(self, since_seq: int = 0, max_bytes: int = 4 * 1024 * 1024) -> Tuple[int, bytes, bool]:
        """Return (next_seq, concatenated_bytes, is_closed) starting from since_seq."""
        with self._cond:
            idx = max(0, int(since_seq or 0))
            total = len(self._chunk_index)
            if idx >= total:
                return total, b"", self.closed
            start_off = self._chunk_index[idx][1]
            end_seq = idx
            acc = 0
            while end_seq < total:
                _, _, clen = self._chunk_index[end_seq]
                if acc > 0 and acc + clen > max_bytes:
                    break
                acc += clen
                end_seq += 1
            path = self.recording_path
            is_closed = self.closed
            mem_tail = b""
            if not path or not os.path.isfile(path):
                # Fallback to in-memory ring if disk file unavailable
                mem_tail = b"".join(buf for s, buf in self._chunks if idx <= s < end_seq)
                return end_seq, mem_tail, is_closed

        try:
            with open(path, "rb") as fp:
                fp.seek(start_off)
                data = fp.read(acc)
            return end_seq, data, is_closed
        except OSError:
            return idx, b"", is_closed

    def iter_from_start(
        self,
        *,
        idle_timeout: float = 45.0,
        chunk_timeout: float = 30.0,
    ) -> Iterator[bytes]:
        """Yield full container bytes from byte 0 (tailing disk file while active)."""
        with self._cond:
            self._pull_readers += 1
            self.pull_connected = True
            deadline = time.monotonic() + idle_timeout
            while self.init_chunk is None and not self.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._pull_readers = max(0, self._pull_readers - 1)
                    self.pull_connected = self._pull_readers > 0
                    return
                self._cond.wait(timeout=min(0.5, remaining))
            path = self.recording_path

        if not path or not os.path.isfile(path):
            with self._cond:
                self._pull_readers = max(0, self._pull_readers - 1)
                self.pull_connected = self._pull_readers > 0
            return

        try:
            offset = 0
            with open(path, "rb") as fp:
                while True:
                    fp.seek(offset)
                    data = fp.read(262144)
                    if data:
                        offset += len(data)
                        yield data
                        continue
                    with self._cond:
                        if self.bytes_received > offset:
                            continue
                        if self.closed:
                            break
                        if time.monotonic() - self.last_chunk_at > chunk_timeout:
                            break
                        self._cond.wait(timeout=0.4)
        finally:
            with self._cond:
                self._pull_readers = max(0, self._pull_readers - 1)
                self.pull_connected = self._pull_readers > 0

    def wait_and_iter(
        self,
        *,
        idle_timeout: float = 45.0,
        chunk_timeout: float = 30.0,
    ) -> Iterator[bytes]:
        """Yield initialization chunk followed by live chunks until EOF or timeout."""
        with self._cond:
            self._pull_readers += 1
            self.pull_connected = True
            deadline = time.monotonic() + idle_timeout
            while self.init_chunk is None and not self.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._pull_readers = max(0, self._pull_readers - 1)
                    self.pull_connected = self._pull_readers > 0
                    return
                self._cond.wait(timeout=min(0.5, remaining))
            init = self.init_chunk

        if init is None:
            with self._cond:
                self._pull_readers = max(0, self._pull_readers - 1)
                self.pull_connected = self._pull_readers > 0
            return

        try:
            yield init
            cursor = 1
            while True:
                batch: List[Tuple[int, bytes]] = []
                with self._cond:
                    if self._chunks:
                        if self._chunks[0][0] > cursor:
                            cursor = self._chunks[0][0]
                        batch = [(seq, buf) for seq, buf in self._chunks if seq >= cursor]
                    if not batch:
                        if self.closed:
                            break
                        if time.monotonic() - self.last_chunk_at > chunk_timeout:
                            break
                        self._cond.wait(timeout=0.5)
                        continue
                for seq, buf in batch:
                    yield buf
                    cursor = seq + 1
        finally:
            with self._cond:
                self._pull_readers = max(0, self._pull_readers - 1)
                self.pull_connected = self._pull_readers > 0

    def status(self) -> Dict[str, object]:
        now = time.monotonic()
        with self._cond:
            return {
                "sid": self.sid,
                "title": self.title,
                "width": self.width,
                "height": self.height,
                "fps": self.fps,
                "mime_type": self.mime_type,
                "chunk_count": self._next_seq,
                "bytes_received": self.bytes_received,
                "has_init": self.init_chunk is not None,
                "closed": self.closed,
                "error": self.error,
                "pull_connected": self.pull_connected,
                "recording_path": self.recording_path or "",
                "age_s": round(max(0.0, now - self.created_at), 2),
                "idle_s": round(max(0.0, now - self.last_chunk_at), 2),
            }


class ScreenIngestHub:
    """Registry of active browser screen/tab capture ingest sessions."""

    MAX_SESSIONS = 8

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, ScreenSession] = {}

    def _sweep_locked(self) -> None:
        now = time.monotonic()
        stale = [
            sid
            for sid, s in self._sessions.items()
            if (s.closed and s.closed_at and now - s.closed_at > 1800.0)
            or (not s.pull_connected and not s.closed and now - s.last_chunk_at > 90.0)
        ]
        for sid in stale:
            old = self._sessions.pop(sid, None)
            if old:
                old.close("expired")
                old.cleanup_recording()

        while len(self._sessions) >= self.MAX_SESSIONS:
            oldest_sid = min(self._sessions, key=lambda k: self._sessions[k].created_at)
            old = self._sessions.pop(oldest_sid, None)
            if old:
                old.close("evicted")
                old.cleanup_recording()

    def create(
        self,
        *,
        title: str = "Tab / Screen Cast",
        width: int = 0,
        height: int = 0,
        fps: int = 30,
        mime_type: str = "video/webm",
    ) -> ScreenSession:
        with self._lock:
            self._sweep_locked()
            sid = uuid.uuid4().hex[:12]
            sess = ScreenSession(
                sid,
                title=title,
                width=width,
                height=height,
                fps=fps,
                mime_type=mime_type,
            )
            self._sessions[sid] = sess
            return sess

    def get(self, sid: str) -> Optional[ScreenSession]:
        with self._lock:
            return self._sessions.get(sid)

    def push(self, sid: str, data: bytes) -> Optional[ScreenSession]:
        sess = self.get(sid)
        if not sess:
            return None
        sess.push(data)
        return sess

    def stop(self, sid: str, reason: str = "stopped") -> bool:
        sess = self.get(sid)
        if not sess:
            return False
        sess.close(reason=reason)
        return True

    def stop_all(self, reason: str = "stopped") -> int:
        with self._lock:
            sessions = list(self._sessions.values())
        count = 0
        for s in sessions:
            if not s.closed:
                s.close(reason=reason)
                count += 1
        return count

    def list_status(self) -> List[Dict[str, object]]:
        with self._lock:
            sessions = list(self._sessions.values())
        return [s.status() for s in sessions]


def _select_h264_encoder(ffmpeg_bin: str) -> str:
    """Detect best H.264 encoder supported by ffmpeg_bin (cached per binary path)."""
    with _ENCODER_LOCK:
        cached = _ENCODER_CACHE.get(ffmpeg_bin)
        if cached:
            return cached

    chosen = "libx264"
    try:
        out = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
        if sys.platform == "darwin" and "h264_videotoolbox" in out:
            chosen = "h264_videotoolbox"
        elif "libx264" in out:
            chosen = "libx264"
        elif "libopenh264" in out:
            chosen = "libopenh264"
    except Exception:
        pass

    with _ENCODER_LOCK:
        _ENCODER_CACHE[ffmpeg_bin] = chosen
    return chosen


def choose_screen_bitrate(width: int = 0, height: int = 0) -> Tuple[str, str, str]:
    """Scale target H.264 bitrate by captured height so crispness matches native media."""
    h = int(height or 0)
    if h <= 0 and width > 0:
        h = int(round(width * 9 / 16))
    if h >= 2160:
        return "16000k", "20000k", "40000k"
    if h >= 1440:
        return "12000k", "15000k", "30000k"
    if h >= 1080:
        return "8000k", "10000k", "20000k"
    if h >= 720:
        return "5000k", "6500k", "13000k"
    return "3500k", "4500k", "9000k"


def build_screen_ffmpeg_cmd(
    ffmpeg_bin: str,
    pull_url: str,
    *,
    width: int = 0,
    height: int = 0,
    fps: int = 30,
    max_height: int = 0,
    out_format: str = "hls",
    out_target: str = "",
) -> List[str]:
    """Build ffmpeg command converting live browser chunks to H.264+AAC HLS or MPEG-TS."""
    safe_fps = max(15, min(60, int(fps or 30)))
    gop = safe_fps
    encoder = _select_h264_encoder(ffmpeg_bin)
    bitrate, maxrate, bufsize = choose_screen_bitrate(width, height)

    mh = int(max_height or 0)
    if mh > 0:
        vf = (
            f"scale='if(gt(ih,{mh}),trunc(iw*{mh}/ih/2)*2,trunc(iw/2)*2)'"
            f":'if(gt(ih,{mh}),{mh},trunc(ih/2)*2)'"
        )
    else:
        vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2"

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-fflags",
        "+genpts",
        "-analyzeduration",
        "1000000",
        "-probesize",
        "500000",
        "-seekable",
        "0",
        "-i",
        pull_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-vf",
        vf,
        "-r",
        str(safe_fps),
    ]

    if encoder == "h264_videotoolbox":
        cmd += [
            "-c:v",
            "h264_videotoolbox",
            "-allow_sw",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            bitrate,
            "-maxrate",
            maxrate,
            "-bufsize",
            bufsize,
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
        ]
    elif encoder == "libx264":
        cmd += [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-profile:v",
            "high",
            "-level",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            bitrate,
            "-maxrate",
            maxrate,
            "-bufsize",
            bufsize,
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-sc_threshold",
            "0",
        ]
    else:
        cmd += [
            "-c:v",
            encoder,
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            bitrate,
            "-g",
            str(gop),
        ]

    cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000"]

    if out_format == "mpegts":
        cmd += [
            "-f",
            "mpegts",
            "-mpegts_flags",
            "resend_headers",
            "-flush_packets",
            "1",
            out_target or "pipe:1",
        ]
    else:
        out_dir = os.path.dirname(out_target)
        seg_pat = os.path.join(out_dir, "seg%05d.ts")
        cmd += [
            "-f",
            "hls",
            "-hls_time",
            "1",
            "-hls_list_size",
            "10",
            "-hls_flags",
            "delete_segments+independent_segments+omit_endlist",
            "-hls_allow_cache",
            "0",
            "-hls_segment_filename",
            seg_pat,
            out_target,
        ]
    return cmd


class _TsBroadcaster:
    """Single-ffmpeg MPEG-TS stdout pump with multi-client ring-buffer replay.

    DLNA TVs and VR players often send HEAD or a short probe GET before opening
    the main playback connection; this keeps ffmpeg running once and starts new
    GET readers aligned cleanly on a 188-byte MPEG-TS sync boundary near live.
    """

    def __init__(self, stdout_pipe, *, max_bytes: int = 4 * 1024 * 1024) -> None:
        self._pipe = stdout_pipe
        self._max_bytes = max_bytes
        self._cond = threading.Condition()
        self._chunks: collections.deque = collections.deque()  # (seq, data)
        self._next_seq = 0
        self._buffered_bytes = 0
        self._pat_seq: Optional[int] = None
        self._eof = False
        self.ready = threading.Event()
        self._thread = threading.Thread(target=self._pump, daemon=True, name="slc-screen-ts-pump")
        self._thread.start()

    @staticmethod
    def _contains_pat_sync(data: bytes) -> bool:
        """Scan 188-byte-aligned positions for MPEG-TS PAT packet (sync 0x47, PID 0x0000)."""
        n = len(data)
        i = 0
        while i + 188 <= n:
            if data[i] == 0x47:
                if (data[i + 1] & 0x1F) == 0 and data[i + 2] == 0:
                    return True
                i += 188
            else:
                nxt = data.find(b"\x47", i + 1)
                if nxt < 0:
                    break
                i = nxt
        return False

    def _pump(self) -> None:
        try:
            while True:
                buf = self._pipe.read(16384)
                if not buf:
                    break
                has_pat = self._contains_pat_sync(buf)
                with self._cond:
                    seq = self._next_seq
                    self._next_seq += 1
                    self._chunks.append((seq, buf))
                    self._buffered_bytes += len(buf)
                    if has_pat:
                        self._pat_seq = seq
                    while len(self._chunks) > 1 and self._buffered_bytes > self._max_bytes:
                        _, old = self._chunks.popleft()
                        self._buffered_bytes = max(0, self._buffered_bytes - len(old))
                    self.ready.set()
                    self._cond.notify_all()
        except Exception:
            pass
        finally:
            try:
                self._pipe.close()
            except Exception:
                pass
            with self._cond:
                self._eof = True
                self.ready.set()
                self._cond.notify_all()

    def iter_stream(self) -> Iterator[bytes]:
        with self._cond:
            if self._chunks:
                first_seq = self._chunks[0][0]
                if self._pat_seq is not None and self._pat_seq >= first_seq:
                    cursor = self._pat_seq
                else:
                    # Start up to ~8 chunks (~128KB) behind live edge for rapid lock-on.
                    cursor = max(first_seq, self._next_seq - 8)
            else:
                cursor = 0

        while True:
            batch: List[Tuple[int, bytes]] = []
            with self._cond:
                if self._chunks:
                    if self._chunks[0][0] > cursor:
                        cursor = self._chunks[0][0]
                    batch = [(s, d) for s, d in self._chunks if s >= cursor]
                if not batch:
                    if self._eof:
                        break
                    self._cond.wait(timeout=0.5)
                    continue
            for seq, chunk in batch:
                yield chunk
                cursor = seq + 1


def _wait_hls_ready(pipeline: MediaPipeline, m3u8_path: str, timeout: float) -> bool:
    """Wait until index.m3u8 exists with at least one listed segment."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if os.path.isfile(m3u8_path) and os.path.getsize(m3u8_path) > 0:
            try:
                with open(m3u8_path, "r", encoding="utf-8", errors="ignore") as f:
                    body = f.read()
                if ".ts" in body:
                    return True
            except OSError:
                pass
        if not pipeline.is_alive():
            return False
        time.sleep(0.15)
    return os.path.isfile(m3u8_path) and os.path.getsize(m3u8_path) > 0


def start_screen_hls(
    pull_url: str,
    *,
    ip: str = "127.0.0.1",
    port: int = 0,
    tv: str = "",
    title: str = "Tab / Screen Cast",
    width: int = 0,
    height: int = 0,
    fps: int = 30,
    max_height: int = 0,
    startup_timeout: float = 18.0,
) -> Tuple[Optional[object], str, Optional[MediaPipeline]]:
    """Spawn ffmpeg converting pull_url into rolling live HLS and serve via HTTP."""
    from . import media_path

    ffmpeg_bin = _ffmpeg_bin()
    if not ffmpeg_bin:
        log("screen-cast: ffmpeg not found", logging.ERROR)
        return None, "", None

    pipeline = MediaPipeline(name="screen-hls")
    out_dir = pipeline.create_temp_dir("slc-screen-hls-")
    m3u8_path = os.path.join(out_dir, "index.m3u8")

    cmd = build_screen_ffmpeg_cmd(
        ffmpeg_bin,
        pull_url,
        width=width,
        height=height,
        fps=fps,
        max_height=max_height,
        out_format="hls",
        out_target=m3u8_path,
    )
    log(f"screen-cast(hls): starting ffmpeg {os.path.basename(ffmpeg_bin)}", logging.INFO)
    pipeline.spawn(cmd)

    if not _wait_hls_ready(pipeline, m3u8_path, timeout=startup_timeout):
        log("screen-cast(hls): ffmpeg produced no playable playlist before timeout", logging.ERROR)
        pipeline.close()
        return None, "", None

    handler = _make_dir_server(out_dir, tv=tv)
    httpd, actual_port = bind_server_with_fallback(ip, port or 0, handler, max_attempts=20)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="slc-screen-hls-http").start()
    local_url = f"http://{ip}:{actual_port}{media_path(pull_url, title, 'm3u8')}"
    log(f"screen-cast(hls): serving live HLS on {local_url}", logging.INFO)
    return httpd, local_url, pipeline


def start_screen_ts(
    pull_url: str,
    *,
    ip: str = "127.0.0.1",
    port: int = 0,
    tv: str = "",
    title: str = "Tab / Screen Cast",
    width: int = 0,
    height: int = 0,
    fps: int = 30,
    max_height: int = 0,
    startup_timeout: float = 18.0,
) -> Tuple[Optional[object], str, Optional[MediaPipeline]]:
    """Spawn persistent ffmpeg outputting MPEG-TS and serve via live broadcaster."""
    from . import media_path

    ffmpeg_bin = _ffmpeg_bin()
    if not ffmpeg_bin:
        log("screen-cast: ffmpeg not found", logging.ERROR)
        return None, "", None

    pipeline = MediaPipeline(name="screen-ts")
    cmd = build_screen_ffmpeg_cmd(
        ffmpeg_bin,
        pull_url,
        width=width,
        height=height,
        fps=fps,
        max_height=max_height,
        out_format="mpegts",
        out_target="pipe:1",
    )
    log(f"screen-cast(ts): starting persistent ffmpeg {os.path.basename(ffmpeg_bin)}", logging.INFO)
    proc = pipeline.spawn(cmd, stdout=subprocess.PIPE)
    broadcaster = _TsBroadcaster(proc.stdout)

    if not broadcaster.ready.wait(timeout=startup_timeout) or (
        not pipeline.is_alive() and broadcaster._buffered_bytes == 0
    ):
        log("screen-cast(ts): ffmpeg produced no MPEG-TS output before timeout", logging.ERROR)
        pipeline.close()
        return None, "", None

    class _ScreenTsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _send_headers(self):
            self.send_response(200)
            self.send_header("Content-Type", MIME)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_LIVE_CF)
            self.send_header("Connection", "close")
            self.end_headers()

        def do_HEAD(self):
            if tv and self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            self._send_headers()

        def do_GET(self):
            if tv and self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            self._send_headers()
            try:
                for chunk in broadcaster.iter_stream():
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    _PROXY_STATS["bytes_served"] += len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd, actual_port = bind_server_with_fallback(ip, port or 0, _ScreenTsHandler, max_attempts=20)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="slc-screen-ts-http").start()
    local_url = f"http://{ip}:{actual_port}{media_path(pull_url, title, 'ts')}"
    log(f"screen-cast(ts): serving live MPEG-TS on {local_url}", logging.INFO)
    return httpd, local_url, pipeline
