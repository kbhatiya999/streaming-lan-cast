"""Unified Media Engine: stream probing, source resolution, and media server negotiation."""

import json
import os
import re
import subprocess
import tempfile
import urllib.parse
import urllib.request

from ..config import NO_WINDOW
from .source import Source
from ..utils import (
    _safe_unlink,
    _streamlink_cmd,
    streamlink_has_plugin,
    log,
)


def _quality_rank(q):
    s = str(q or "").lower().strip()
    if s.startswith("8k") or "4320" in s:
        return (4320, 0)
    if s.startswith("6k") or "3160" in s or "3200" in s:
        return (3160, 0)
    if s.startswith("5k") or "2880" in s:
        return (2880, 0)
    if s.startswith("4k") or "2160" in s or s == "uhd":
        return (2160, 0)
    if s.startswith("2k") or "1440" in s or s == "qhd":
        return (1440, 0)
    if s.startswith("1080") or s == "fhd":
        m = re.search(r"1080p(\d+)?", s)
        return (1080, int(m.group(1)) if m and m.group(1) else 0)
    if s.startswith("720") or s == "hd":
        m = re.search(r"720p(\d+)?", s)
        return (720, int(m.group(1)) if m and m.group(1) else 0)
    if s.startswith("480") or s == "sd":
        return (480, 0)
    if s.startswith("360"):
        return (360, 0)
    if s.startswith("240"):
        return (240, 0)
    m = re.match(r"(\d+)p(\d+)?", s)
    if m:
        return (int(m.group(1)), int(m.group(2) or 0))
    m2 = re.search(r"(\d{3,4})", s)
    return (int(m2.group(1)), 0) if m2 else (-1, 0)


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

        if not streamlink_has_plugin(target):
            return ProbeResult(True, "", "")          # no plugin: don't let streamlink visit it; don't block
        opts = ["--json"]
        if header_cfg:
            opts += ["--config", header_cfg]
        try:
            out = subprocess.run(_streamlink_cmd(*opts, "--", target),
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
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


def _resolve_hls_url(page_url, quality, hdr_map, caps=None):
    """Resolve a page URL to the source's own HLS playlist URL with streamlink, so the native Shaka
    player (which needs HLS, not a TS pipe) can play sites that aren't a fetchable .m3u8 (Twitch, Kick,
    YouTube, etc.). Twitch resolves to its low-latency HLS. Returns '' if streamlink can't resolve the
    stream. Only asks for the URL (--stream-url); it does not stream or transcode."""
    from ..media.renditions import streamlink_selection
    if not streamlink_has_plugin(page_url):
        return ""                                  # it would only visit the page itself; nothing to resolve
    spec, extra = streamlink_selection(quality or "best", caps)
    opts = ["--stream-url"] + extra
    if extra or spec != "best":
        log(f"streamlink: quality {quality or 'best'} -> '{spec}' {' '.join(extra)}".rstrip())
    if "twitch.tv" in page_url:
        opts += ["--twitch-low-latency"]          # Twitch's native LL-HLS = the low latency we want
    cfg = _write_header_config([f"{k}={v}" for k, v in (hdr_map or {}).items()])
    if cfg:
        opts += ["--config", cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", page_url, spec),
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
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


def _load_handoff(args, hmap):
    """The Source the control server probed and chose from (--source FILE), so the worker casts that
    choice without probing again. Sets args.source_obj (core.source.Source, headers restored from the
    worker's own header channel), args.media_url (the chosen target), args.handoff (the rest). The file
    carries signed URLs, so it's removed once read."""
    if isinstance(getattr(args, "source_obj", None), Source):
        if not getattr(args, "handoff", None):
            args.handoff = {}
        return
    args.source_obj, args.handoff = None, {}
    path = getattr(args, "source", "") or ""
    if not isinstance(path, str) or not path:
        return
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        src = Source.from_dict(data["source"])
    except Exception as e:
        log(f"engine: source handoff {path} unreadable ({type(e).__name__}); probing instead")
        return
    finally:
        _safe_unlink(path)
    src.auth.headers = dict(hmap)
    args.source_obj, args.handoff = src, data
    args.media_url = data.get("target") or src.url
    if data.get("quality"):
        args.quality = data["quality"]
    log(f"engine: source from the control server: {src.describe()}; cast "
        + (data.get("rendition") or "as is") + (" [FORCED]" if data.get("forced") else ""))


def _publish_session(session, src, args):
    """Record what this cast serves (core/session_record.py), which is what the control server reports
    to the popup: the delivery strategy, whether the cast carries its own timeline (seek controls), and
    what is being played."""
    from .session_record import write_session
    adapter = getattr(src, "resolver", "") if src is not None else ""
    if not adapter:
        adapter = "generic"
    handoff = getattr(args, "handoff", None)
    if not isinstance(handoff, dict):
        handoff = {}
    rendition = session.rendition or handoff.get("rendition", "")
    if not isinstance(rendition, str):
        rendition = ""
    extra = getattr(session, "extra", None) or {}
    seek_via = extra.get("seek_via", "") if isinstance(extra, dict) else ""
    # a live-style stream of a finished video (hls-ts) is seekable by re-casting at the new time
    seek = "vod" if (session.is_vod or seek_via == "recast") else "none"
    from ..utils import _redact_url
    pinned = (getattr(args, "strategy", "") or "") if isinstance(getattr(args, "strategy", ""), str) else ""
    raw_pb = getattr(args, "pinned_by", "")
    pinned_by = raw_pb if isinstance(raw_pb, str) else ""
    if not pinned_by:
        handoff_pb = handoff.get("pinned_by", "")
        pinned_by = handoff_pb if isinstance(handoff_pb, str) else ""
    params = handoff.get("params", {})
    if not params and getattr(args, "params", ""):
        try:
            params = json.loads(args.params)
        except Exception:
            params = {}
    if not isinstance(params, dict):
        params = {}
    write_session(
        pid=os.getpid(), adapter=adapter, strategy=session.strategy or "",
        local_url=session.local_url or "",
        timeline=("vod" if session.is_vod else (src.timeline.kind if src is not None else "live")),
        seek=seek, seek_via=seek_via, t_offset=float(extra.get("t_offset", 0.0) or 0.0) if isinstance(extra, dict) else 0.0,
        duration=float(session.duration or (src.timeline.duration if src is not None else 0) or 0),
        window_s=float(src.timeline.window_s) if src is not None else 0.0,
        rendition=rendition, forced=bool(session.forced or handoff.get("forced")),
        pinned=pinned,
        pinned_by=pinned_by,
        source=src.describe() if src is not None else "",
        page_url=_redact_url(getattr(args, "url", "")) if isinstance(getattr(args, "url", None), str) else "",
        params=params,
        result="starting",
        evidence="loading media...",
        metrics={"t": 0.0, "t_max": 0.0, "stalls": 0, "bytes_served": 0, "first_play_s": None, "error": ""},
    )
    log(f"engine: session = {adapter} / {session.strategy or '?'}, timeline "
        f"{'vod (popup offers seek)' if seek == 'vod' else 'live edge (no seek)'}"
        + (f", {rendition}" if rendition else ""))


def prepare_media_server(args, ip, caps, tv=""):
    """Unified Media Engine: prepares and launches the media server via core.orchestrator."""
    from .orchestrator import cast_session
    return cast_session(args, ip, caps, tv=tv)
