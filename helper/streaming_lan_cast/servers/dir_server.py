"""Directory HTTP server for locally remuxed HLS streams and parallel downloads."""

import http.server
import os
import re
import time

from ..config import DLNA_VOD_CF, _PROXY_STATS


def _make_dir_server(root, tv=""):
    """CORS-enabled static file server rooted at root (ffmpeg HLS output dir and downloaded file)."""
    class _DirHandler(http.server.SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def __init__(self, *a, **k):
            super().__init__(*a, directory=root, **k)

        def log_message(self, *a):
            pass

        def translate_path(self, path):
            clean = path.split("?", 1)[0]
            m = re.match(r"^/[0-9a-f]{8}(/.*)$", clean)
            if m:
                clean = m.group(1)
            if clean.endswith(".m3u8") and not os.path.exists(os.path.join(root, clean.lstrip("/"))):
                if os.path.exists(os.path.join(root, "index.m3u8")):
                    clean = "/index.m3u8"
            return super().translate_path(clean)

        def guess_type(self, path):
            if path.endswith(".m3u8"):
                return "application/x-mpegurl"
            if path.endswith(".ts"):
                return "video/mp2t"
            if path.endswith((".m4s", ".mp4")):
                return "video/mp4"
            if path.endswith(".webm"):
                return "video/webm"
            return super().guess_type(path)

        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
            super().end_headers()

        def do_HEAD(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            fpath = self.translate_path(self.path)
            if fpath.endswith(".ts") and not os.path.exists(fpath):
                for _ in range(20):
                    time.sleep(0.25)
                    if os.path.exists(fpath):
                        break
            super().do_HEAD()

        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            fpath = self.translate_path(self.path)
            if fpath.endswith(".ts") and not os.path.exists(fpath):
                for _ in range(20):
                    time.sleep(0.25)
                    if os.path.exists(fpath):
                        break
            rng = (self.headers.get("Range") or "").strip()
            m = re.match(r"bytes=(\d*)-(\d*)$", rng)
            if m and (m.group(1) or m.group(2)) and os.path.isfile(fpath):
                try:
                    size = os.path.getsize(fpath)
                    start = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2)))
                    end = min(int(m.group(2)), size - 1) if (m.group(1) and m.group(2)) else size - 1
                    if start >= size or start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Type", self.guess_type(fpath))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.end_headers()
                    with open(fpath, "rb") as f:
                        f.seek(start)
                        left = end - start + 1
                        while left > 0:
                            chunk = f.read(min(65536, left))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            _PROXY_STATS["bytes_served"] += len(chunk)
                            left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            super().do_GET()

    return _DirHandler
