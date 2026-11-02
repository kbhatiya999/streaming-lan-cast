"""On-demand DASH HTTP server and manifest generator."""

import http.server
import json
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from ..config import NO_WINDOW
from ..utils import _ytdlp_cmd, log


def _youtube_format_urls(page_url, format_ids):
    """Fetch newly issued source URLs for YouTube format IDs."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return {}
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        fmts = json.loads(out.stdout or "").get("formats") or []
    except Exception as e:
        log(f"cast: yt-dlp re-resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return {}
    want = {str(i) for i in format_ids}
    return {str(f["format_id"]): f["url"] for f in fmts
            if str(f.get("format_id")) in want and f.get("url") and f.get("protocol") == "https"}


def _dash_url_refresher(page_url, format_ids, upstreams, min_gap=10.0):
    """Auto-refresh upstream DASH URLs when YouTube tokens expire."""
    lock = threading.Lock()
    last = [0.0]

    def _clen(u):
        return urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("clen", [""])[0]

    def refresh(path, stale):
        with lock:
            cur = upstreams.get(path)
            if cur and cur != stale:
                return cur
            if time.monotonic() - last[0] < min_gap:
                return None
            last[0] = time.monotonic()
            got = _youtube_format_urls(page_url, format_ids.values())
            renewed = 0
            for p, fid in format_ids.items():
                new = got.get(str(fid))
                if new and _clen(new) == _clen(upstreams.get(p, "")):
                    upstreams[p] = new
                    renewed += 1
            log(f"cast: re-resolved the youtube urls ({renewed}/{len(format_ids)} renewed)")
            new = upstreams.get(path)
            return new if new != stale else None

    return refresh


def _probe_dash_ranges(url, ua):
    """Probe byte offsets for DASH MP4 header (init) and index (sidx)."""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-262143", "User-Agent": ua})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            head = r.read()
    except Exception as e:
        log(f"cast: DASH probe fetch failed: {type(e).__name__}: {str(e)[:60]}")
        return None
    off, moov_end, sidx = 0, 0, None
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if size <= 0:
            break
        if typ == b"moov":
            moov_end = off + size
        elif typ == b"sidx":
            sidx = (off, off + size - 1)
            break
        off += size
    if moov_end and sidx:
        return (moov_end - 1, sidx[0], sidx[1])
    log(f"cast: DASH probe found no mp4 index (moov={bool(moov_end)}, first bytes {head[4:8]!r})")
    return None


def _build_mpd(duration, vlist, a):
    """Build static on-demand DASH manifest (MPD)."""
    ar = a["_ranges"]
    ab = int((a.get("tbr") or 128) * 1000)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
           'profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" '
           f'mediaPresentationDuration="PT{float(duration):.3f}S" minBufferTime="PT2S">',
           '  <Period>']
    for i, v in enumerate(vlist):
        vr = v["_ranges"]
        vb = int((v.get("tbr") or 5000) * 1000)
        out += ['    <AdaptationSet contentType="video" mimeType="video/mp4">',
                f'      <Representation id="v{i}" bandwidth="{vb}" codecs="{v.get("vcodec")}" '
                f'width="{int(v.get("width") or 0)}" height="{int(v.get("height") or 0)}" '
                f'frameRate="{int(v.get("fps") or 30)}">',
                f'        <BaseURL>video{i}.mp4</BaseURL>',
                f'        <SegmentBase indexRange="{vr[1]}-{vr[2]}"><Initialization range="0-{vr[0]}"/></SegmentBase>',
                '      </Representation>',
                '    </AdaptationSet>']
    out += ['    <AdaptationSet contentType="audio" mimeType="audio/mp4">',
            f'      <Representation id="a" bandwidth="{ab}" codecs="{a.get("acodec")}" '
            f'audioSamplingRate="{int(a.get("asr") or 44100)}">',
            '        <BaseURL>audio.mp4</BaseURL>',
            f'        <SegmentBase indexRange="{ar[1]}-{ar[2]}"><Initialization range="0-{ar[0]}"/></SegmentBase>',
            '      </Representation>',
            '    </AdaptationSet>',
            '  </Period>',
            '</MPD>', '']
    return "\n".join(out)


def _make_dash_server(mpd_text, upstreams, ua, tv="", refresh=None):
    """Serve manifest.mpd and forward byte-range fragment requests to upstream origin CDN."""
    class _DashHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")
            self.send_header("Cache-Control", "no-store")

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            path = self.path.split("?")[0]
            if path == "/manifest.mpd":
                body = mpd_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/dash+xml")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            up = upstreams.get(path)
            if not up:
                self.send_error(404)
                return
            hdrs = {"User-Agent": ua}
            if self.headers.get("Range"):
                hdrs["Range"] = self.headers["Range"]

            def _refuse(code):
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                except Exception:
                    pass

            try:
                try:
                    r = urllib.request.urlopen(urllib.request.Request(up, headers=hdrs), timeout=20)
                except urllib.error.HTTPError as e:
                    fresh = refresh(path, up) if refresh and e.code in (403, 410) else None
                    if not fresh:
                        raise
                    log(f"cast: DASH {path} refused by the source: {e.code}; retrying on fresh URL")
                    r = urllib.request.urlopen(urllib.request.Request(fresh, headers=hdrs), timeout=20)
            except urllib.error.HTTPError as e:
                log(f"cast: DASH {path} refused by source: {e.code}")
                _refuse(e.code)
                return
            except OSError as e:
                log(f"cast: DASH {path} unreachable: {type(e).__name__}: {str(e)[:60]}")
                _refuse(502)
                return

            try:
                with r:
                    self.send_response(r.status)
                    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        if r.headers.get(h):
                            self.send_header(h, r.headers[h])
                    self._cors()
                    self.end_headers()
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError as e:
                log(f"cast: DASH {path} broke mid-body: {type(e).__name__}: {str(e)[:60]}")

    return _DashHandler
