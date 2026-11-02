"""HTTP server handler for direct file VOD with byte-range sliced streaming."""

import http.server
import re
import urllib.error
import urllib.request

from ..config import DLNA_VOD_CF
from ..utils import log


def make_file_vod_handler(source_url, headers=None, tv="", mime="video/mp4"):
    """Serve a direct remote media file (mp4/webm) via HTTP range requests."""
    seen = {"n": 0}
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0")
    meta = {"size": 0, "mime": mime or "video/mp4"}

    try:
        import requests
        _sess = requests.Session()
    except ImportError:
        _sess = None
    _cffi_sess = None
    try:
        from curl_cffi import requests as cffi_requests
        _cffi_sess = cffi_requests.Session()
    except ImportError:
        pass

    _IMPERSONATE_OWNS = ("user-agent", "accept", "accept-encoding", "accept-language",
                         "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest")

    def _fetch(h, stream=True):
        if _sess is not None:
            r = _sess.get(source_url, headers=h, stream=stream, timeout=15)
            if r.status_code in (403, 410) and _cffi_sess is not None:
                r.close()
                ch = {k: v for k, v in h.items() if k.lower() not in _IMPERSONATE_OWNS}
                r = _cffi_sess.get(source_url, headers=ch, stream=stream, timeout=15, impersonate="chrome")
            return r
        req = urllib.request.Request(source_url, headers=h)
        try:
            return urllib.request.urlopen(req, timeout=15)
        except urllib.error.HTTPError as e:
            return e

    def _probe_meta():
        if meta["size"] > 0:
            return meta["size"], meta["mime"]
        try:
            h = dict(hdrs)
            h["Range"] = "bytes=0-0"
            r = _fetch(h, stream=True)
            status = getattr(r, "status_code", getattr(r, "code", getattr(r, "status", 0)))
            if r is not None and status in (200, 206):
                cr = getattr(r, "headers", {}).get("Content-Range") or getattr(r, "headers", {}).get("content-range") or ""
                m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
                if m:
                    meta["size"] = int(m.group(1))
                elif (getattr(r, "headers", {}).get("Content-Length") or getattr(r, "headers", {}).get("content-length") or "").isdigit():
                    meta["size"] = int(getattr(r, "headers", {}).get("Content-Length") or getattr(r, "headers", {}).get("content-length"))
                ct = getattr(r, "headers", {}).get("Content-Type") or getattr(r, "headers", {}).get("content-type")
                if ct and ct.startswith("video/"):
                    meta["mime"] = ct
            if hasattr(r, "close"):
                r.close()
            if meta["size"] == 0:
                h2 = {k: v for k, v in hdrs.items() if k.lower() != "range"}
                r2 = _fetch(h2, stream=True)
                if r2 is not None:
                    status2 = getattr(r2, "status_code", getattr(r2, "code", getattr(r2, "status", 0)))
                    if status2 in (200, 206):
                        clen = getattr(r2, "headers", {}).get("Content-Length") or getattr(r2, "headers", {}).get("content-length") or ""
                        if clen.isdigit():
                            meta["size"] = int(clen)
                        ct = getattr(r2, "headers", {}).get("Content-Type") or getattr(r2, "headers", {}).get("content-type")
                        if ct and ct.startswith("video/"):
                            meta["mime"] = ct
                    if hasattr(r2, "close"):
                        r2.close()
        except Exception as e:
            log(f"vod file probe failed: {e}")
        return meta["size"], meta["mime"]

    class FileVodHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def log_message(self, *a):
            pass

        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")

        def do_HEAD(self):
            self._serve(head=True)

        def do_GET(self):
            self._serve(head=False)

        def _serve(self, head):
            if self._foreign():
                self.send_error(403)
                return
            req_range = self.headers.get("Range")
            total_size, ct = _probe_meta()
            m = re.match(r"bytes=(\d*)-(\d*)$", req_range.strip()) if req_range else None

            if seen["n"] < 40:
                seen["n"] += 1
                log(f"vod file: {self.command} {req_range or 'whole file'} ({total_size // 1024}KB, {ct})")

            try:
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("transferMode.dlna.org", "Streaming")
                    self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
                    if total_size > 0:
                        self.send_header("Content-Length", str(total_size))
                    self.send_header("Connection", "keep-alive" if total_size > 0 else "close")
                    self.end_headers()
                    if not head:
                        self._stream_slices(0, total_size - 1 if total_size > 0 else None)
                    return

                a, b = m.group(1), m.group(2)
                if not a:
                    start = max(0, total_size - int(b)) if total_size > 0 else 0
                    end = total_size - 1 if total_size > 0 else None
                else:
                    start = int(a)
                    end = int(b) if b else (total_size - 1 if total_size > 0 else None)

                if total_size > 0 and start >= total_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                clen = (end - start + 1) if end is not None else None
                crange = f"bytes {start}-{end}/{total_size if total_size > 0 else '*'}" if end is not None else None

                self.send_response(206)
                self.send_header("Content-Type", ct)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("transferMode.dlna.org", "Streaming")
                self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
                if crange:
                    self.send_header("Content-Range", crange)
                if clen is not None:
                    self.send_header("Content-Length", str(clen))
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                if not head:
                    self._stream_slices(start, end)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _stream_slices(self, start, end):
            pos = start
            SLICE_MAX = 5 * 1024 * 1024
            while end is None or pos <= end:
                want_end = min(end, pos + SLICE_MAX - 1) if end is not None else (pos + SLICE_MAX - 1)
                h = dict(hdrs)
                h["Range"] = f"bytes={pos}-{want_end}"
                up = _fetch(h, stream=True)
                if up is None:
                    break
                status = getattr(up, "status_code", getattr(up, "code", getattr(up, "status", 0)))
                if status not in (200, 206):
                    if hasattr(up, "close"):
                        up.close()
                    break
                if status == 200 and pos != 0:
                    if hasattr(up, "close"):
                        up.close()
                    break
                bytes_in_slice = 0
                if hasattr(up, "iter_content"):
                    for chunk in up.iter_content(262144):
                        if not chunk:
                            continue
                        if end is not None and pos + len(chunk) > end + 1:
                            chunk = chunk[:(end + 1 - pos)]
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        pos += len(chunk)
                        bytes_in_slice += len(chunk)
                        if end is not None and pos > end:
                            break
                else:
                    while True:
                        chunk = up.read(262144)
                        if not chunk:
                            break
                        if end is not None and pos + len(chunk) > end + 1:
                            chunk = chunk[:(end + 1 - pos)]
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        pos += len(chunk)
                        bytes_in_slice += len(chunk)
                        if end is not None and pos > end:
                            break
                if hasattr(up, "close"):
                    up.close()
                if status == 200:
                    break
                if bytes_in_slice == 0:
                    break
                cr = getattr(up, "headers", {}).get("Content-Range") or getattr(up, "headers", {}).get("content-range") or ""
                m_tot = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
                if m_tot and meta["size"] == 0:
                    meta["size"] = int(m_tot.group(1))
                if end is None and m_tot and pos >= int(m_tot.group(1)):
                    break

    return FileVodHandler
