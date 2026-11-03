"""Unified Media Engine: stream probing, source resolution, and media server negotiation."""

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

from ..config import NO_WINDOW
from ..utils import (
    _safe_unlink,
    _streamlink_cmd,
    log,
)
from .session import DeviceCaps, MediaSession


def _quality_rank(q):
    m = re.match(r"(\d+)p(\d+)?", q)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (-1, 0)


def _yt_codec_family(vc):
    vc = vc or ""
    if vc.startswith("av01"):
        return "AV1"
    if vc.startswith(("vp9", "vp09")):
        return "VP9"
    if vc.startswith("avc"):
        return "H.264"
    return (vc.split(".")[0] or "?")[:6]


def _proto_target(url):
    """Prefix the streamlink protocol plugin so it's selected regardless of the URL's
    extension/query (.m3u8 -> hls://, .mpd -> dash://; otherwise passed as-is)."""
    low = url.lower()
    if ".m3u8" in low:
        return "hls://" + url
    if ".mpd" in low:
        return "dash://" + url
    return url


class ProbeResult(dict):
    """Result of stream probe supporting dict access, attribute access, and tuple unpacking."""
    def __init__(self, ok: bool, reason: str = "", detail: str = "", **kwargs):
        super().__init__(
            ok=ok,
            status="ok" if ok else reason,
            reason=reason,
            detail=detail,
            **kwargs,
        )
        self.ok = ok
        self.reason = reason
        self.detail = detail

    def __iter__(self):
        # Tuple unpacking compatibility: (ok, reason, detail)
        return iter((self.ok, self.reason, self.detail))


def probe_stream(target, header_cfg="", headers=None):
    """Pre-flight a sniffed media target with `streamlink --json` so a doomed cast
    (DRM-protected, offline, unsupported) fails fast with a clear reason instead of
    silently leaving the TV black. Returns ProbeResult(ok, reason, detail):
      ok=True             -> streamlink resolved playable streams
      reason='drm'        -> DRM-protected (uncasteable by design)
      reason='unplayable' -> no plugin / offline / geo-blocked / other resolve failure
    Never raises: if the probe itself can't run, it soft-passes so a transient hiccup
    doesn't block a stream that might actually play."""
    from contextlib import ExitStack
    with ExitStack() as stack:
        if headers and not header_cfg:
            cfg = _write_header_config(headers)
            if cfg:
                stack.callback(_safe_unlink, cfg)
                header_cfg = cfg

        opts = ["--json"]
        if header_cfg:
            opts += ["--config", header_cfg]
        try:
            out = subprocess.run(_streamlink_cmd(*opts, "--", target),
                                 capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
            data = json.loads(out.stdout or "{}")
        except Exception:
            return ProbeResult(True, "", "")          # couldn't probe -> don't block the cast
        if data.get("streams"):
            return ProbeResult(True, "", "")
        err = (data.get("error") or "").strip()
        low = err.lower()
        if "drm" in low or "protected" in low:
            return ProbeResult(False, "drm", err)
        return ProbeResult(False, "unplayable", (err or "streamlink could not resolve the stream"))


def _source_reachable(url, headers):
    """True if a small authenticated GET of url succeeds, i.e. the cast's own reverse-proxy could serve
    it. Used to override a streamlink 'unplayable' verdict for an already-resolved CDN playlist or DASH
    manifest that streamlink's resolver rejects but the proxy serves fine (streamlink has no handler for
    a bare manifest; some hosts only hand their fragmented-MP4 media playlist to a plain GET). headers is
    the replay list ('Name=Value'); a manifest needs only Referer/Origin/User-Agent, so the Cookie is not
    sent. A source that declares its own key delivery (SAMPLE-AES, ContentProtection) is reported
    unreachable so the DRM rejection stands."""
    try:
        h = {}
        for x in (headers or []):
            name, sep, value = x.partition("=")
            if sep and name.lower() in ("referer", "origin", "user-agent"):
                h[name] = value
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-65535"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(200_000)
    except Exception:
        return False
    if body[:64].lstrip().startswith(b"#EXTM3U"):
        return b"SAMPLE-AES" not in body          # plain/AES-128 HLS is castable; SAMPLE-AES is DRM
    if "dash+xml" in ct or (body.lstrip()[:1] == b"<" and b"<MPD" in body[:4096]):
        return b"ContentProtection" not in body   # a protected presentation stands rejected, like SAMPLE-AES
    return "mpegurl" in ct or ct.startswith("video/")


def _declares_drm(url, headers):
    """True when a playlist or manifest declares key delivery of its own: SAMPLE-AES in an HLS
    playlist, or ContentProtection in a DASH manifest. Such a stream needs the page's license
    exchange to play, which a cast receiver does not have. headers as for _source_reachable."""
    try:
        h = {}
        for x in (headers or []):
            name, sep, value = x.partition("=")
            if sep and name.lower() in ("referer", "origin", "user-agent"):
                h[name] = value
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-65535"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(200_000)
    except Exception:
        return False
    if body[:64].lstrip().startswith(b"#EXTM3U"):
        return b"SAMPLE-AES" in body
    if "dash+xml" in ct or (body.lstrip()[:1] == b"<" and b"<MPD" in body[:4096]):
        return b"ContentProtection" in body
    return False


_REPLAY_HEADERS = {"referer", "origin", "user-agent", "cookie"}


def parse_replay_headers(raw):
    """Parse the extension's headers payload (JSON object {Name: Value}) into streamlink
    'Name=Value' strings. Sanitised: allow-listed names only, no CR/LF, bounded length/count."""
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    out = []
    for k, v in obj.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if k.lower() not in _REPLAY_HEADERS:
            continue
        if any(c in k or c in v for c in ("\r", "\n")):
            continue
        out.append(f"{k}={v[:4096]}")
        if len(out) >= 6:
            break
    return out


_QUALITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")   # must start alphanumeric (no leading '-')
_ITAG_RE = re.compile(r"^itag:[A-Za-z0-9]+$")               # the quality menu picks an exact yt-dlp format id


def _safe_quality(value):
    """Quality selector, validated. streamlink takes it as a trailing POSITIONAL, so an
    unvalidated value like '--http-proxy=...' could masquerade as a streamlink option; restrict
    it to a conservative charset and fall back to 'best'. 'itag:<id>' is also allowed (the quality menu
    picks one); run_cast intercepts it before streamlink, so it never reaches streamlink as an arg."""
    value = (value or "").strip()
    return value if (value and (_QUALITY_RE.match(value) or _ITAG_RE.match(value))) else "best"


def _write_header_config(headers):
    """Write replay headers to a PRIVATE (0600) streamlink --config file and return its path
    ('' if none). Credentials (Cookie) then reach streamlink via the config file instead of argv:
    argv is world-readable via /proc/<pid>/cmdline, a config file is owner-only."""
    if not headers:
        return ""
    try:
        fd, path = tempfile.mkstemp(prefix="slc-hdr-", suffix=".conf")   # mkstemp creates 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for h in headers:
                f.write(f"http-header={h}\n")
        return path
    except OSError:
        return ""


def _headers_list_to_map(headers):
    h = {}
    for x in (headers or []):
        k, sep, v = x.partition("=")
        if sep:
            h[k] = v
    return h


def _resolve_hls_url(page_url, quality, hdr_map):
    """Resolve a page URL to the source's own HLS playlist URL with streamlink, so the native Shaka
    player (which needs HLS, not a TS pipe) can play sites that aren't a fetchable .m3u8 (Twitch, Kick,
    YouTube, etc.). Twitch resolves to its low-latency HLS. Returns '' if streamlink can't resolve the
    stream. Only asks for the URL (--stream-url); it does not stream or transcode."""
    opts = ["--stream-url"]
    if "twitch.tv" in page_url:
        opts += ["--twitch-low-latency"]          # Twitch's native LL-HLS = the low latency we want
    cfg = _write_header_config([f"{k}={v}" for k, v in (hdr_map or {}).items()])
    if cfg:
        opts += ["--config", cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", page_url, quality or "best"),
                             capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
        url = ""
        for ln in (out.stdout or "").splitlines():   # --stream-url prints the resolved URL on stdout
            ln = ln.strip()
            if ln.startswith("http"):
                url = ln
        if not url:
            log(f"cast: streamlink could not resolve a stream ({(out.stderr or '').strip()[-120:]})")
        return url
    except Exception as e:
        log(f"cast: streamlink resolve error: {type(e).__name__}: {str(e)[:80]}")
        return ""
    finally:
        if cfg:
            _safe_unlink(cfg)


def _hls_is_vod(url, hdr_map):
    """True if the HLS at url is a finite VOD (it carries #EXT-X-ENDLIST or #EXT-X-PLAYLIST-TYPE:VOD),
    so it can be cast as a seekable BUFFERED stream instead of LIVE. Follows one master -> variant hop
    to reach the media playlist. Returns False on any error or when it can't tell, so a live stream is
    never wrongly marked seekable."""
    def _peek(u):
        h = dict(hdr_map or {})
        h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=6) as r:
            return r.read(3_000_000).decode("utf-8", "replace")   # keep original case: signed URLs are case-sensitive

    def _has_endlist(text):
        t = text.lower()
        return "#ext-x-endlist" in t or "#ext-x-playlist-type:vod" in t

    try:
        text = _peek(url)
        if _has_endlist(text):
            return True
        if "#ext-x-stream-inf" in text.lower():        # master playlist: the ENDLIST is in the variant
            for ln in text.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    return _has_endlist(_peek(urllib.parse.urljoin(url, ln)))   # ln keeps its original case
        return False
    except Exception:
        return False


def _classify_source(url, hdr_map):
    """Probe the cast source once. Returns (kind, is_vod, container, low_latency): kind 'file' for a direct
    media file (served with byte-range seeking), 'hls' for a playlist (reverse-proxied), or 'dash' for a
    DASH manifest (served rewritten at /live.mpd; the receiver fetches the media from the origin);
    container is the extension to expose ('mp4'/'webm'/'mpd'); low_latency marks an LL-HLS media playlist.
    A direct file is always seekable; an HLS with #EXT-X-ENDLIST or a static DASH is too. Falls back to
    ('hls', False, 'mp4', False) on any error, i.e. the current live behavior."""
    try:
        h = dict(hdr_map or {})
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-8191"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            head = r.read(8192)
    except Exception:
        u = url.split("?")[0].lower()
        if u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
            return ("file", True, "webm" if u.endswith(".webm") else "mp4", False)
        if u.endswith(".mpd"):
            return ("dash", False, "mpd", False)
        return ("hls", False, "mp4", False)
    u = url.split("?")[0].lower()
    if "mpegurl" in ct or u.endswith(".m3u8") or head[:7] == b"#EXTM3U":
        # a low-latency media playlist (blocking reload / partial segments) has a short live window, so
        # the cast must ride near the edge with a shallow buffer or Shaka can't find enough to start.
        ll = b"CAN-BLOCK-RELOAD" in head or b"#EXT-X-PART" in head or b"PRELOAD-HINT" in head
        return ("hls", _hls_is_vod(url, hdr_map), "mp4", ll)
    # A DASH manifest travels under its own type, a bare .mpd path, or just as XML whose root is <MPD>
    # (hosts serve it as text/xml or octet-stream too). type="dynamic" marks a live presentation; a
    # static one (the default) is a seekable VOD.
    if "dash+xml" in ct or u.endswith(".mpd") or (head.lstrip()[:1] == b"<" and b"<MPD" in head):
        return ("dash", b'type="dynamic"' not in head, "mpd", False)
    if ct.startswith(("video/", "audio/")) or u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
        return ("file", True, "webm" if ("webm" in ct or u.endswith(".webm")) else "mp4", False)
    return ("hls", False, "mp4", False)


def _resolve_youtube(*args, **kwargs):
    from ..adapters.youtube import _resolve_youtube as fn
    return fn(*args, **kwargs)


def _start_youtube_remux(*args, **kwargs):
    from ..adapters.youtube import _start_youtube_remux as fn
    return fn(*args, **kwargs)


def _mp4_moov_at_end(*args, **kwargs):
    from ..adapters.generic_file import _mp4_moov_at_end as fn
    return fn(*args, **kwargs)


def _start_file_remux(*args, **kwargs):
    from ..adapters.generic_file import _start_file_remux as fn
    return fn(*args, **kwargs)


def prepare_media_server(args, ip, caps, tv=""):
    """Unified Media Engine: inspects the target media/page URL, negotiates optimal
    renditions based on device capabilities via the adapter registry, and launches the HTTP server.

    Returns a MediaSession instance."""
    from contextlib import ExitStack
    from ..adapters import ADAPTER_REGISTRY, StreamlinkPipeAdapter

    page_url = args.url or ""
    media_url = args.media_url or ""
    target = _proto_target(media_url) if media_url else page_url

    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(args.add_header or [])
    hmap = _headers_list_to_map(hdrs)

    with ExitStack() as stack:
        cfg = _write_header_config(hdrs)
        if cfg:
            stack.callback(_safe_unlink, cfg)
        args._header_cfg = cfg
        cleanups = []

        def _cleanup_pending():
            for c in cleanups:
                try:
                    c()
                except Exception:
                    pass
        stack.callback(_cleanup_pending)

        session = None
        # Iterate through registered adapters in priority order
        for adapter in ADAPTER_REGISTRY:
            if adapter.can_handle(args, target, hmap):
                session = adapter.prepare(args, ip, caps, tv, hmap, cleanups)
                if session:
                    break

        if not session:
            # Universal fallback to Streamlink pipe
            fallback = StreamlinkPipeAdapter()
            session = fallback.prepare(args, ip, caps, tv, hmap, cleanups)

        if session:
            # Transfer ownership of cfg cleanup to session and disarm stack
            stack.pop_all()
            if cfg:
                session.add_cleanup(lambda p=cfg: _safe_unlink(p))
            return session

    return None
