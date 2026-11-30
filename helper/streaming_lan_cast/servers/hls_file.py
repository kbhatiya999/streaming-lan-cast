"""An HLS VOD (MPEG-TS segments, plain or AES-128) served as ONE seekable MPEG-TS file.

A renderer whose HLS player fails (4XVR) but which plays and seeks files gets a real file: a known length,
byte ranges, and the bytes at every offset. TS segments concatenated are a valid TS stream (their own
timestamps run on), so the file is the decrypted segments end to end.

The layout is computed up front without downloading the video: one `Range: bytes=0-0` per segment gives
its size (Content-Range total). An AES-128 segment's plain size is its ciphertext minus 1-16 bytes of
PKCS#7 padding, and TS segments are whole 188-byte packets, so the plain size is the one multiple of 188
in [cipher-16, cipher-1]. A request for any byte range then fetches (and decrypts) only the segments that
cover it, through a small cache with read-ahead.
"""

import bisect
import collections
import http.server
import logging
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

from ..config import DLNA_VOD_CF, MIME, _PROXY_STATS
from ..core.pacer import NullPacer, PacerBase
from ..utils import log
from .fetch import FetchClient
from .manifest.crypto import parse_key_tag

TS = 188


class Segment:
    __slots__ = ("url", "duration", "method", "key_url", "iv", "size", "offset")

    def __init__(self, url, duration, method="NONE", key_url="", iv=b""):
        self.url, self.duration, self.method, self.key_url, self.iv = url, duration, method, key_url, iv
        self.size = 0
        self.offset = 0


class NotServable(Exception):
    """This HLS can't be laid out as one TS file (live, fMP4, byte-range segments, SAMPLE-AES...)."""


def pick_variant(master_text: str, base: str, max_height: int = 0) -> str:
    """The highest-bandwidth variant the device can show (by RESOLUTION height; 0 = any)."""
    best, best_bw = "", -1
    lines = master_text.splitlines()
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next((u.strip() for u in lines[i + 1:] if u.strip() and not u.startswith("#")), "")
        bw = int((re.search(r"BANDWIDTH=(\d+)", ln) or [0, 0])[1] or 0)
        h = int((re.search(r"RESOLUTION=\d+x(\d+)", ln) or [0, 0])[1] or 0)
        if max_height and h and h > max_height:
            continue
        if bw > best_bw and uri:
            best, best_bw = urllib.parse.urljoin(base, uri), bw
    return best


def parse_media_playlist(text: str, base: str) -> List[Segment]:
    if "#EXT-X-ENDLIST" not in text:
        raise NotServable("not a finished (VOD) playlist")
    if "#EXT-X-MAP" in text:
        raise NotServable("fMP4 segments (#EXT-X-MAP)")
    if "#EXT-X-BYTERANGE" in text:
        raise NotServable("byte-range segments")
    m = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    seq = int(m.group(1)) if m else 0
    segs, dur, method, key_url, iv_attr = [], 0.0, "NONE", "", ""
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("#EXTINF:"):
            try:
                dur = float(s[8:].split(",")[0])
            except ValueError:
                dur = 0.0
        elif s.startswith("#EXT-X-KEY:"):
            a = parse_key_tag(s) or {}
            method = (a.get("METHOD") or "NONE").upper()
            if method not in ("NONE", "AES-128"):
                raise NotServable(f"{method} encryption")
            key_url = urllib.parse.urljoin(base, a.get("URI", "")) if method == "AES-128" else ""
            iv_attr = a.get("IV", "")
        elif s and not s.startswith("#"):
            n = seq + len(segs)
            iv = b""
            if method == "AES-128":
                iv = bytes.fromhex(iv_attr[2:].rjust(32, "0")) if iv_attr.lower().startswith("0x") \
                    else n.to_bytes(16, "big")
            segs.append(Segment(urllib.parse.urljoin(base, s), dur, method, key_url, iv))
            dur = 0.0
    if not segs:
        raise NotServable("no segments")
    return segs


def plain_size(cipher_len: int) -> int:
    """An AES-128 TS segment's decrypted size: the multiple of 188 within its 1-16 bytes of padding."""
    if cipher_len <= 0 or cipher_len % 16:
        raise NotServable(f"ciphertext of {cipher_len} bytes isn't whole AES blocks")
    for n in range(cipher_len - 1, cipher_len - 17, -1):
        if n > 0 and n % TS == 0:
            return n
    raise NotServable(f"a {cipher_len}-byte encrypted segment isn't whole TS packets")


def aes128_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-128-CBC without unpadding (the layout trims the padding). pycryptodome (a streamlink
    dependency, in the helper's venv) or cryptography when importable, else the openssl command."""
    try:
        from Crypto.Cipher import AES
        return AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return d.update(data) + d.finalize()
    except ImportError:
        pass
    import shutil
    import subprocess
    ossl = shutil.which("openssl")
    if not ossl:
        raise IOError("no AES-128 decryptor (pycryptodome, cryptography or openssl)")
    return subprocess.run([ossl, "enc", "-d", "-aes-128-cbc", "-nopad", "-K", key.hex(), "-iv", iv.hex()],
                          input=data, capture_output=True, check=True, timeout=30).stdout


class HlsFile:
    """The file: its layout, and the bytes at any offset."""

    def __init__(
        self,
        url: str,
        headers: Dict[str, str],
        max_height: int = 0,
        workers: int = 4,
        pacer: Optional[PacerBase] = None,
    ):
        self.pacer = pacer or NullPacer()
        self.client = FetchClient(pacer=self.pacer, default_headers=dict(headers or {}))
        self.workers = workers
        t0 = time.monotonic()
        text, final = self._text(url)
        if "#EXT-X-STREAM-INF" in text:
            v = pick_variant(text, final, max_height)
            if not v:
                raise NotServable("master playlist without a usable variant")
            text, final = self._text(v)
        self.segments = parse_media_playlist(text, final)
        self._keys: Dict[str, bytes] = {}
        self._probe_sizes()
        off = 0
        for s in self.segments:
            s.offset = off
            off += s.size
        self.size = off
        self.duration = sum(s.duration for s in self.segments)
        self._starts = [s.offset for s in self.segments]
        self._cache: "collections.OrderedDict[int, bytes]" = collections.OrderedDict()
        self._inflight: Dict[int, threading.Event] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=3)
        enc = sum(1 for s in self.segments if s.method == "AES-128")
        log(f"hls-file: {len(self.segments)} segments, {self.duration:.0f}s, {self.size / 1e6:.1f} MB"
            + (f", {enc} AES-128" if enc else "") + f"; laid out in {time.monotonic() - t0:.1f}s")

    # -- layout ---------------------------------------------------------------------------------------
    def _text(self, url):
        r = self.client.fetch(url, timeout=15)
        try:
            if r.status_code >= 400:
                raise NotServable(f"playlist HTTP {r.status_code}")
            return r.read().decode("utf-8", "replace"), url
        finally:
            r.close()

    def _remote_size(self, url: str) -> int:
        for attempt in range(3):
            r = self.client.fetch(url, timeout=15, range_header="bytes=0-0")
            try:
                cr = r.headers.get("Content-Range") or ""
                m = re.search(r"/(\d+)\s*$", cr)
                if r.status_code == 206 and m:
                    return int(m.group(1))
                if r.status_code == 200 and r.headers.get("Content-Length"):
                    return int(r.headers["Content-Length"])
                if r.status_code < 400:
                    raise NotServable(f"segment size unknown (HTTP {r.status_code}, no length)")
            finally:
                r.close()
            time.sleep(0.5 * (attempt + 1))
        raise NotServable(f"segment size probe failed (HTTP {r.status_code})")

    def _probe_sizes(self):
        def one(seg):
            n = self._remote_size(seg.url)
            seg.size = plain_size(n) if seg.method == "AES-128" else n
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            list(ex.map(one, self.segments))

    # -- bytes ----------------------------------------------------------------------------------------
    def _key(self, url: str) -> bytes:
        k = self._keys.get(url)
        if k is None:
            r = self.client.fetch(url, timeout=15)
            try:
                k = r.read()
                if r.status_code >= 400 or len(k) != 16:
                    raise IOError(f"AES key: HTTP {r.status_code}, {len(k)} bytes")
            finally:
                r.close()
            self._keys[url] = k
        return k

    def _fetch_segment(self, i: int) -> bytes:
        seg = self.segments[i]
        last = None
        seg_t = sum(s.duration for s in self.segments[:i])
        for attempt in range(3):
            try:
                r = self.client.fetch(seg.url, timeout=30, media_t=seg_t)
                try:
                    if r.status_code >= 400:
                        raise IOError(f"HTTP {r.status_code}")
                    data = r.read()
                finally:
                    r.close()
                if seg.method == "AES-128":
                    data = aes128_cbc_decrypt(self._key(seg.key_url), seg.iv, data[: len(data) // 16 * 16])
                if len(data) != seg.size:     # keep the layout exact: trim padding / fill a short read
                    if len(data) < seg.size:
                        log(f"hls-file: segment {i} is {len(data)} bytes, expected {seg.size}", logging.WARNING)
                    data = data[: seg.size] + b"\xff" * max(0, seg.size - len(data))
                return data
            except Exception as e:
                last = e
                time.sleep(0.5 * (attempt + 1))
        raise IOError(f"segment {i} failed: {last}")

    def segment(self, i: int) -> bytes:
        while True:
            with self._lock:
                if i in self._cache:
                    self._cache.move_to_end(i)
                    return self._cache[i]
                ev = self._inflight.get(i)
                mine = ev is None
                if mine:
                    ev = self._inflight[i] = threading.Event()
            if not mine:
                ev.wait(60)
                continue
            try:
                data = self._fetch_segment(i)
                with self._lock:
                    self._cache[i] = data
                    while len(self._cache) > 10:
                        self._cache.popitem(last=False)
                return data
            finally:
                with self._lock:
                    self._inflight.pop(i, None)
                ev.set()

    def prefetch(self, i: int, ahead: int = 2):
        for j in range(i + 1, min(i + 1 + ahead, len(self.segments))):
            seg_t = sum(s.duration for s in self.segments[:j])
            if self.pacer.would_wait(seg_t):          # past the window: no read-ahead (no count, no log)
                continue
            with self._lock:
                busy = j in self._cache or j in self._inflight
            if not busy:
                self._pool.submit(self._safe_segment, j)

    def _safe_segment(self, j):
        try:
            self.segment(j)
        except Exception as e:
            log(f"hls-file: read-ahead of segment {j} failed: {e}", logging.DEBUG)

    def index_at(self, offset: int) -> int:
        return max(0, bisect.bisect_right(self._starts, offset) - 1)

    def close(self):
        self._pool.shutdown(wait=False, cancel_futures=True)


def make_file_handler(hf: HlsFile, tv: str):
    class FileHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def handle(self):
            # Keep-alive: a renderer that seeks drops its idle connection while we wait for the next
            # request line. That's normal, so log it at debug instead of a socketserver traceback.
            try:
                super().handle()
            except (ConnectionResetError, BrokenPipeError, TimeoutError) as e:
                log(f"hls-file: {self.client_address[0]} closed the connection ({type(e).__name__})",
                    logging.DEBUG)

        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")

        def _range(self):
            m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
            if not m or not (m.group(1) or m.group(2)):
                return None
            a, b = m.group(1), m.group(2)
            if a:
                return int(a), min(int(b) if b else hf.size - 1, hf.size - 1)
            return max(0, hf.size - int(b)), hf.size - 1

        def _head(self, code, start, end):
            self.send_response(code)
            self.send_header("Content-Type", MIME)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{hf.size}")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

        def do_HEAD(self):
            if self._foreign():
                self.send_error(403); return
            self._head(200, 0, hf.size - 1)

        def do_POST(self):
            if self._foreign():
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            if p in ("/append", "/append_item"):
                try:
                    import json
                    length = int(self.headers.get("Content-Length", 0) or 0)
                    body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else "{}"
                    data = json.loads(body)
                    resp = json.dumps({"ok": True, "total_duration": hf.duration, "size": hf.size}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                except Exception as e:
                    import json
                    err = json.dumps({"ok": False, "error": str(e)}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
            else:
                self.send_error(404)

        def do_GET(self):
            if self._foreign():
                self.send_error(403); return
            rng = self._range()
            start, end = rng if rng else (0, hf.size - 1)
            if start >= hf.size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{hf.size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            i = hf.index_at(start)
            if start > 0:
                log(f"hls-file: read from {start / 1e6:.1f} MB (segment {i}, ~{sum(s.duration for s in hf.segments[:i]):.0f}s)",
                    logging.DEBUG)
            self._head(206 if rng else 200, start, end)
            pos = start
            try:
                while pos <= end and i < len(hf.segments):
                    seg = hf.segments[i]
                    data = hf.segment(i)
                    hf.prefetch(i)
                    a = pos - seg.offset
                    b = min(seg.size, end - seg.offset + 1)
                    chunk = data[a:b]
                    self.wfile.write(chunk)
                    _PROXY_STATS["bytes_served"] = _PROXY_STATS.get("bytes_served", 0) + len(chunk)
                    pos += len(chunk)
                    i += 1
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                log(f"hls-file: serving {start}-{end} stopped at {pos}: {e}", logging.WARNING)
                self.close_connection = True

    return FileHandler
