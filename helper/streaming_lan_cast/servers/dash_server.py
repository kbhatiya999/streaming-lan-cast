"""On-demand DASH HTTP server and manifest generator."""

import http.server
import json
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from ..config import NO_WINDOW, _PROXY_STATS
from ..core.pacer import NullPacer, PacerBase
from ..utils import _ytdlp_cmd, log
from .fetch import FetchClient, FetchError


def _youtube_format_urls(page_url, format_ids):
    """Fetch newly issued source URLs for YouTube format IDs via SiteRegistry."""
    from ..sites import SiteRegistry
    return SiteRegistry.resolve(page_url).refresh_stream_urls(page_url, list(format_ids))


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


def _scan_mp4_index(buf: bytes):
    off, moov_end, sidx = 0, 0, None
    while off + 8 <= len(buf):
        size = int.from_bytes(buf[off:off + 4], "big")
        typ = buf[off + 4:off + 8]
        if size == 1 and off + 16 <= len(buf):
            size = int.from_bytes(buf[off + 8:off + 16], "big")
        if size <= 0:
            break
        if typ == b"moov":
            moov_end = off + size
        elif typ == b"sidx":
            sidx = (off, off + size - 1)
            break
        off += size
    return moov_end, sidx


def _probe_dash_ranges(url, ua, max_probe_bytes: int = 4 * 1024 * 1024):
    """Probe byte offsets for DASH MP4 header (init) and index (sidx), extending past 512KB when needed."""
    client = FetchClient(NullPacer(), default_headers={"User-Agent": ua})
    try:
        head = client.fetch_bytes(url, headers={"Range": "bytes=0-262143"}, timeout=15)
    except Exception as e:
        log(f"cast: DASH probe fetch failed: {type(e).__name__}: {str(e)[:60]}")
        return None
    moov_end, sidx = _scan_mp4_index(head)
    if (not moov_end or not sidx) and len(head) >= 262144:
        try:
            tail = client.fetch_bytes(url, headers={"Range": "bytes=262144-524287"}, timeout=15)
            if tail:
                head = head + tail
                moov_end, sidx = _scan_mp4_index(head)
        except Exception:
            pass
    while (not moov_end or not sidx) and len(head) < max_probe_bytes and len(head) >= 524288:
        next_end = min(max_probe_bytes - 1, len(head) + 524288 - 1)
        if next_end < len(head):
            break
        try:
            more = client.fetch_bytes(url, headers={"Range": f"bytes={len(head)}-{next_end}"}, timeout=15)
        except Exception:
            break
        if not more:
            break
        head = head + more
        moov_end, sidx = _scan_mp4_index(head)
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


def _make_dash_server(mpd_text, upstreams, ua, tv="", refresh=None, pacer=None):
    """Serve manifest.mpd and forward byte-range fragment requests to upstream origin CDN."""
    client = FetchClient(pacer=pacer or NullPacer(), default_headers={"User-Agent": ua})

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
            m_id = re.match(r"^/[0-9a-f]{8}(/.*)$", path)
            if m_id:
                path = m_id.group(1)
            if path == "/manifest.mpd" or path.endswith(".mpd"):
                body = mpd_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/dash+xml")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                _PROXY_STATS["bytes_served"] += len(body)
                return
            up = upstreams.get(path)
            if not up:
                self.send_error(404)
                return
            range_hdr = self.headers.get("Range")

            def _refuse(code):
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                except Exception:
                    pass

            try:
                r = client.fetch(up, range_header=range_hdr, timeout=20)
                if r.status_code in (403, 410) and refresh:
                    fresh = refresh(path, up)
                    if fresh:
                        log(f"cast: DASH {path} refused by the source: {r.status_code}; retrying on fresh URL")
                        r.close()
                        r = client.fetch(fresh, range_header=range_hdr, timeout=20)
                if r.status_code >= 400:
                    code = r.status_code
                    r.close()
                    log(f"cast: DASH {path} refused by source: {code}")
                    _refuse(code)
                    return
            except FetchError as e:
                log(f"cast: DASH {path} unreachable: {e.reason}")
                _refuse(e.code if e.code >= 400 else 502)
                return
            except OSError as e:
                log(f"cast: DASH {path} unreachable: {type(e).__name__}: {str(e)[:60]}")
                _refuse(502)
                return

            try:
                self.send_response(r.status_code)
                for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    val = r.headers.get(h) or r.headers.get(h.lower())
                    if val:
                        self.send_header(h, val)
                self._cors()
                self.end_headers()
                for chunk in r.iter_content(65536):
                    self.wfile.write(chunk)
                    _PROXY_STATS["bytes_served"] += len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError as e:
                log(f"cast: DASH {path} broke mid-body: {type(e).__name__}: {str(e)[:60]}")
            finally:
                r.close()

    return _DashHandler
