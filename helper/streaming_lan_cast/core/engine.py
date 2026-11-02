"""Unified Media Engine: stream probing, source resolution, and media server negotiation."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request

from ..config import MIME, NO_WINDOW, VOD_PULL_WAIT, VOD_SPOOL_DIR
from ..utils import (
    _ffmpeg_bin,
    _PDEATHSIG,
    _safe_unlink,
    _streamlink_cmd,
    _ytdlp_cmd,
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


def probe_stream(target, header_cfg=""):
    """Pre-flight a sniffed media target with `streamlink --json` so a doomed cast
    (DRM-protected, offline, unsupported) fails fast with a clear reason instead of
    silently leaving the TV black. Returns (ok, reason, detail):
      ok=True             -> streamlink resolved playable streams
      reason='drm'        -> DRM-protected (uncasteable by design)
      reason='unplayable' -> no plugin / offline / geo-blocked / other resolve failure
    Never raises: if the probe itself can't run, it soft-passes so a transient hiccup
    doesn't block a stream that might actually play. header_cfg is a private streamlink
    --config file with the replay headers (keeps Cookie out of argv)."""
    opts = ["--json"]
    if header_cfg:
        opts += ["--config", header_cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", target),
                             capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return True, "", ""          # couldn't probe -> don't block the cast
    if data.get("streams"):
        return True, "", ""
    err = (data.get("error") or "").strip()
    low = err.lower()
    if "drm" in low or "protected" in low:
        return False, "drm", err
    return False, "unplayable", (err or "streamlink could not resolve the stream")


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


def _resolve_youtube(page_url, max_h=2160, itag=None, codecs="avc"):
    """yt-dlp resolve for a YouTube URL. Returns {'kind':'vod', 'video':url, 'audio':url, 'ua':ua,
    'height':h, ...} for a recorded video (streamlink only exposes 360p for those; yt-dlp reaches the
    DASH ladder), {'kind':'live'} for a live stream (kept on streamlink, which gives its 1080p HLS), or
    None when yt-dlp is unavailable / extraction fails. With itag, that exact video format is used (the
    quality menu picks one); otherwise the best direct-URL (non-SABR) format up to max_h is chosen.
    codecs="avc" restricts the pick to H.264 (what the remux muxes into MPEG-TS); codecs="any" ranks
    every codec (av1 > h264 > vp9) for a path that plays the DASH file as-is."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "")
    except Exception as e:
        log(f"cast: yt-dlp resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return None
    if not isinstance(info, dict):
        return None
    # YouTube live broadcast or recording with HLS manifest: extract official HLS master playlist URL
    hls_master = None
    for f in info.get("formats") or []:
        m_url = f.get("manifest_url")
        if m_url and "m3u8" in m_url:
            hls_master = m_url
            break
    if hls_master and (info.get("is_live") or info.get("live_status") in ("is_live", "was_live", "post_live")):
        return {"kind": "live", "hls_url": hls_master, "title": info.get("title")}
    fmts = info.get("formats") or []

    def _direct(f):
        return f.get("url") and f.get("protocol") == "https"

    auds = [f for f in fmts if _direct(f) and f.get("acodec") not in (None, "none")
            and f.get("vcodec") in (None, "none")]
    if not auds:
        return None

    def _vok(f):
        # codecs="avc": H.264 only (what remuxes into MPEG-TS and decodes on every Cast target).
        # codecs="any": the mp4-contained codecs (AV1/H.264) the as-is DASH path can index and play;
        # VP9 rides WebM, whose index this path doesn't parse.
        vc = f.get("vcodec") or ""
        return vc.startswith("avc") if codecs == "avc" else vc.startswith(("av01", "avc"))

    if itag:
        vids = [f for f in fmts if str(f.get("format_id")) == str(itag) and _direct(f)
                and _vok(f) and f.get("acodec") in (None, "none")]
        if not vids:
            return None
        v = vids[0]
    else:
        vids = [f for f in fmts if _direct(f) and _vok(f)
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if not vids:
            return None

        def _vrank(f):
            vc = f.get("vcodec") or ""
            codec_pref = 2 if vc.startswith("av01") else (1 if vc.startswith("avc") else 0)   # av1 > h264 > vp9
            sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0   # prefer SDR (lighter to render than HDR)
            return (f.get("height") or 0, f.get("fps") or 0, sdr, codec_pref, f.get("tbr") or 0)

        v = max(vids, key=_vrank)
    v_avc = None
    if codecs == "any":
        # the as-is DASH path needs mp4 audio too (opus rides WebM); the remux re-encodes to AAC anyway
        auds = [f for f in auds if (f.get("acodec") or "").startswith("mp4a")] or auds
        # companion H.264 rendition for the manifest: the player keeps a variant every TV decodes and
        # picks the best its hardware can actually play (an AV1 profile a decoder rejects would
        # otherwise leave no playable variant at all)
        avcs = [f for f in fmts if _direct(f) and (f.get("vcodec") or "").startswith("avc")
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if avcs and not (v.get("vcodec") or "").startswith("avc"):
            def _arank(f):
                sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0
                return (f.get("height") or 0, f.get("fps") or 0, sdr, f.get("tbr") or 0)

            v_avc = max(avcs, key=_arank)

    # Prefer the original soundtrack. A video with dubbed tracks lists all of them; yt-dlp gives the
    # original the highest language_preference and puts "original" in its format_note, so dubs rank lower.
    def _audio_rank(f):
        note = (f.get("format_note") or "").lower()
        return (f.get("language_preference") or 0, 1 if "original" in note else 0, f.get("tbr") or 0)

    a = max(auds, key=_audio_rank)
    ua = (v.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    return {"kind": "vod", "video": v["url"], "audio": a["url"], "ua": ua, "height": v.get("height"),
            # the picked format dicts and runtime feed the on-demand DASH manifest
            "v": v, "a": a, "v_avc": v_avc, "duration": info.get("duration"),
            # exact format pair for the parallel yt-dlp download of the complete file (chunked, so it
            # runs at line rate where a plain streamed fetch of the same URL is throttled to about
            # playback speed). The file keeps the same H.264 pick as the stream: TV receivers decode
            # H.264 universally, while an AV1 or VP9 file can render black or crash the receiver app.
            "fmt": (f"{v.get('format_id')}+{a.get('format_id')}"
                    if v.get("format_id") and a.get("format_id") else "")}


def _start_youtube_remux(yt, tmpdir):
    """Remux the YouTube H.264 video + audio into a growing MPEG-TS HLS playlist in tmpdir: video is
    copied (no re-encode, so ~free) and audio -> AAC for broad HLS compatibility. Returns the ffmpeg
    Popen, or None if ffmpeg isn't installed. The child is killed with the helper (PDEATHSIG)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ua = yt["ua"]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-user_agent", ua, "-i", yt["video"],
           "-user_agent", ua, "-i", yt["audio"],
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


def _mp4_moov_at_end(url, hdr_map):
    """True if a progressive MP4 keeps its moov after mdat (not fast-start): a Cast receiver never
    reaches the index and sits in 'loading', so the file has to be remuxed to play. False for a
    fast-start MP4 (moov first), a fragmented MP4 (moof, which streams fine), and on any probe
    failure, where casting the file directly is still worth a try."""
    hdrs = {"Range": "bytes=0-262143"}
    hdrs.update(hdr_map)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=12) as r:
            head = r.read(262144)
    except Exception as e:
        log(f"cast: fast-start probe failed: {type(e).__name__}: {str(e)[:60]}")
        return False
    off = 0
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if typ == b"moov":
            return False
        if typ in (b"mdat", b"moof"):
            return typ == b"mdat"
        if size <= 0:
            break
        off += size
    return False


def _start_file_remux(url, hdr_map, tmpdir):
    """Remux a direct media file a Cast device can't start (e.g. a progressive MP4 with its moov at
    the end) into a growing MPEG-TS HLS playlist in tmpdir: video copied (no re-encode), audio -> AAC.
    The event playlist plays while ffmpeg runs and gains #EXT-X-ENDLIST (fully seekable) when it
    finishes. Returns the ffmpeg Popen, or None if ffmpeg isn't installed. Killed with the helper."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    pre = []
    ua = hdr_map.get("User-Agent")
    if ua:
        pre += ["-user_agent", ua]
    extra = "".join(f"{k}: {v}\r\n" for k, v in hdr_map.items() if k.lower() != "user-agent")
    if extra:
        pre += ["-headers", extra]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", url,
           "-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


def prepare_media_server(args, ip, caps, tv=""):
    """Unified Media Engine: inspects the target media/page URL, negotiates optimal
    renditions based on device capabilities, and launches the appropriate HTTP server.
    
    Returns a MediaSession instance."""
    from ..drivers.dlna import didl_vod
    from ..servers import (
        _build_mpd,
        _dash_url_refresher,
        _make_dash_server,
        _make_dir_server,
        _probe_dash_ranges,
        make_file_vod_handler,
        make_handler,
        make_hls_proxy,
        make_vod_handler,
        ThreadingHTTPServer,
        VodSpool,
    )

    page_url = args.url or ""
    media_url = args.media_url or ""
    is_yt = any(h in (page_url or "") for h in ("youtube.com", "youtu.be"))

    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(args.add_header or [])
    hmap = _headers_list_to_map(hdrs)
    cfg = _write_header_config(hdrs)
    cleanups = []
    if cfg:
        cleanups.append(lambda p=cfg: _safe_unlink(p))

    sl_flags = ["--hls-live-edge", str(args.live_edge),
                "--hls-segment-stream-data",
                "--stream-segment-threads", str(args.threads),
                "--hls-playlist-reload-time", "live-edge",
                "--ringbuffer-size", args.ringbuffer]
    extra_sl = ["--config", cfg] if cfg else []
    if args.insecure:
        extra_sl += ["--http-no-ssl-verify"]

    source_url = media_url or page_url
    target = _proto_target(media_url) if media_url else page_url

    is_file = getattr(args, "src_kind", "") == "file"
    if not is_file and not getattr(args, "src_kind", ""):
        k, iv, ctnr, ll = _classify_source(source_url, hmap)
        if k == "file":
            is_file = True

    vod = is_file or bool(getattr(args, "src_vod", False))

    # YouTube VOD Resolution & Remux / DASH negotiation
    yt_dash = None
    yt_refresh = None
    yt_dir = None
    yt_ff = None
    yt_dl = None
    yt_fname = "full.mp4"
    yt = None

    if not is_file and not media_url and is_yt:
        qsel = getattr(args, "quality", "best") or "best"
        im = re.match(r"itag:(\w+)$", qsel)
        qm = re.match(r"(\d+)p?", qsel)
        maxh = int(qm.group(1)) if qm else int(os.environ.get("SLC_YT_MAXH", "2160") or 2160)

        # 1. On-demand DASH negotiation (if device supports DASH, e.g. Google Cast)
        if caps.can_dash and not os.environ.get("SLC_YT_REMUX"):
            yt = _resolve_youtube(page_url, itag=im.group(1), codecs="any") if im else None
            if not (yt and yt.get("kind") in ("vod", "live")):
                yt = _resolve_youtube(page_url, maxh, codecs="any")
            if yt and yt.get("kind") == "vod" and float(yt.get("duration") or 0) > 0:
                ar = _probe_dash_ranges(yt["audio"], yt["ua"])
                vlist, ups = [], {"/audio.mp4": yt["audio"]}
                fids = {"/audio.mp4": yt["a"].get("format_id")}
                for vf in (yt["v"], yt.get("v_avc")):
                    if not vf:
                        continue
                    vr = _probe_dash_ranges(vf["url"], yt["ua"])
                    if vr:
                        vf["_ranges"] = vr
                        ups[f"/video{len(vlist)}.mp4"] = vf["url"]
                        fids[f"/video{len(vlist)}.mp4"] = vf.get("format_id")
                        vlist.append(vf)
                if vlist and ar:
                    yt["a"]["_ranges"] = ar
                    yt_dash = (_build_mpd(yt["duration"], vlist, yt["a"]), ups, yt["ua"])
                    yt_refresh = _dash_url_refresher(page_url, {k: v for k, v in fids.items() if v}, ups)
                    hs = "+".join(f"{int(vf.get('height') or 0)}p" for vf in vlist)
                    log(f"media: youtube VOD -> on-demand DASH ({hs}, full timeline)")
                else:
                    log("media: DASH index probe failed; falling back to local HLS remux")

        # 2. Local HLS Remux negotiation (for DLNA or when DASH is unavailable)
        if yt_dash is None and (yt is None or yt.get("kind") == "vod"):
            codec_pref = "avc" if ("avc" in caps.supported_codecs and not caps.can_dash) else "any"
            yt = _resolve_youtube(page_url, itag=im.group(1), codecs=codec_pref) if im else None
            if not (yt and yt.get("kind") == "vod"):
                yt = _resolve_youtube(page_url, max_h=maxh, codecs=codec_pref)
            if yt and yt.get("kind") == "vod":
                rf = tempfile.mkdtemp(prefix="slc-yt-")
                proc = _start_youtube_remux(yt, rf)
                if proc:
                    log(f"media: youtube VOD -> ffmpeg HLS remux ({yt.get('height')}p)")
                    ready = False
                    for _ in range(60):  # up to 30s
                        if os.path.exists(os.path.join(rf, "index.m3u8")) and \
                           any(fn.startswith("seg") for fn in os.listdir(rf)):
                            ready = True
                            break
                        if proc.poll() is not None:
                            break
                        time.sleep(0.5)
                    if ready:
                        yt_dir = rf
                        yt_ff = proc
                        ytcmd = _ytdlp_cmd()
                        dlf = yt.get("fmt")
                        if ytcmd and dlf:
                            try:
                                dlcmd = ytcmd + ["-f", dlf, "--no-playlist",
                                                 "--merge-output-format", "mp4",
                                                 "-o", os.path.join(rf, yt_fname)]
                                ffb = _ffmpeg_bin()
                                if ffb:
                                    dlcmd += ["--ffmpeg-location", ffb]
                                dllog = open(os.path.join(rf, "yt-dlp.log"), "w")
                                yt_dl = subprocess.Popen(dlcmd + ["--", page_url], stdin=subprocess.DEVNULL,
                                                         stdout=dllog, stderr=subprocess.STDOUT,
                                                         creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
                                dllog.close()
                                log(f"media: downloading the full video in parallel ({yt.get('height')}p file; free seek once it lands)")
                            except Exception as e:
                                yt_dl = None
                                log(f"media: parallel download not started: {type(e).__name__}")

                        def _cleanup_yt(p=proc, d=rf, dl=yt_dl):
                            for pr in (p, dl):
                                if pr:
                                    try:
                                        pr.terminate()
                                        pr.wait(timeout=2)
                                    except Exception:
                                        try:
                                            pr.kill()
                                        except Exception:
                                            pass
                            shutil.rmtree(d, ignore_errors=True)
                        cleanups.append(_cleanup_yt)
                    else:
                        log("media: youtube remux produced no output (ffmpeg failed); falling back")
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        shutil.rmtree(rf, ignore_errors=True)

    # 1. On-demand Direct Video File (byte-range sliced streaming)
    if is_file:
        u_ext = source_url.split("?")[0].lower()
        ext = "webm" if u_ext.endswith(".webm") else "mp4"
        mime = f"video/{ext}"
        local_url = f"http://{ip}:{args.port}/video.{ext}"
        title = args.title or page_url
        meta = didl_vod(local_url, title, mime)
        handler = make_file_vod_handler(source_url, hmap, tv=tv, mime=mime)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand direct file HTTP proxy at {local_url} ({mime})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                            meta=meta, httpd=httpd, cleanups=cleanups)

    # 2. On-demand YouTube DASH
    elif yt_dash is not None:
        local_url = f"http://{ip}:{args.port}/manifest.mpd?vod=1"
        mime = "application/dash+xml"
        title = args.title or (yt.get("title") if yt else None) or page_url
        handler = _make_dash_server(*yt_dash, tv=tv, refresh=yt_refresh)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand YouTube DASH at {local_url} ({mime})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                            duration=float(yt.get("duration") or 0) if yt else 0.0,
                            meta=None, httpd=httpd, cleanups=cleanups)

    # 3. On-demand YouTube HLS Event Remux
    elif yt_dir is not None:
        local_url = f"http://{ip}:{args.port}/index.m3u8" + ("" if caps.needs_clean_url else "?vod=1")
        mime = "application/x-mpegurl"
        title = args.title or (f"{yt.get('height')}p: {page_url}" if yt else page_url)
        meta = didl_vod(local_url, title, mime)
        handler = _make_dir_server(yt_dir, tv=tv)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand YouTube HLS server at {local_url}" + (f" ({yt.get('height')}p)" if yt else ""))
        extra = {"yt_ff": yt_ff, "yt_dl": yt_dl, "yt_dir": yt_dir, "yt_fname": yt_fname}
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                            duration=float(yt.get("duration") or 0) if yt else 0.0,
                            meta=meta, httpd=httpd, cleanups=cleanups, extra=extra)

    # 4. Native HLS Reverse Proxy (for HLS streams when device supports HLS)
    hls_source = None
    ll_hint = False      # a source resolved from its page rides near the live edge (the receiver reads ?ll=1)
    if caps.can_hls and not is_file and yt_dir is None and yt_dash is None:
        if is_yt and yt and yt.get("kind") == "live" and yt.get("hls_url"):
            hls_source = yt["hls_url"]
            ll_hint = True
        elif not media_url and any(site in page_url for site in ("twitch.tv", "kick.com", "youtube.com", "youtu.be")):
            resolved = _resolve_hls_url(page_url, getattr(args, "quality", None), hmap)
            if not resolved:
                time.sleep(2.0)
                resolved = _resolve_hls_url(page_url, getattr(args, "quality", None), hmap)
            if resolved:
                hls_source = resolved
                ll_hint = True
        elif "mpegurl" in _classify_source(source_url, hmap)[0] or source_url.split("?")[0].lower().endswith(".m3u8"):
            hls_source = source_url

    if hls_source:
        marks = []
        if vod:
            marks.append("vod=1")
        elif ll_hint:
            marks.append("ll=1")
        if is_yt or getattr(args, "is_ts", False):
            marks.append("ts=1")

        local_url = f"http://{ip}:{args.port}/live.m3u8"
        if marks and not caps.needs_clean_url:
            local_url += "?" + "&".join(marks)
        mime = "application/x-mpegurl"
        title = args.title or (yt.get("title") if is_yt and yt else None) or page_url
        meta = didl_vod(local_url, title, mime) if vod else None
        fbs, dvrs = [], []
        if getattr(args, "fallback_media", ""):
            try:
                fbs = json.loads(args.fallback_media)
            except Exception:
                pass
        if getattr(args, "dvr_media", ""):
            try:
                dvrs = json.loads(args.dvr_media)
            except Exception:
                pass
        handler = make_hls_proxy(hls_source, hmap, tv=tv,
                                 quality="" if args.quality == "best" else args.quality,
                                 fallbacks=fbs, dvr_urls=dvrs)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: native HLS reverse proxy server at {local_url}" + (" (YouTube Live DVR)" if (is_yt and yt and yt.get("kind") == "live") else ""))
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=vod,
                            meta=meta, httpd=httpd, cleanups=cleanups)

    # 5. Generic Spooled VOD
    elif vod:
        remux = _ffmpeg_bin() if is_yt else None
        shutil.rmtree(VOD_SPOOL_DIR, ignore_errors=True)
        os.makedirs(VOD_SPOOL_DIR, exist_ok=True)
        cleanups.append(lambda: shutil.rmtree(VOD_SPOOL_DIR, ignore_errors=True))
        spool = VodSpool(_streamlink_cmd(*sl_flags, *extra_sl, "--stdout", "--", target, args.quality),
                         os.path.join(VOD_SPOOL_DIR, "source"), remux=remux or "")
        t0 = time.monotonic()
        spool.wait_past(float("inf"), timeout=VOD_PULL_WAIT)
        log(f"media: vod {'pulled' if spool.done else 'still pulling after'} {time.monotonic() - t0:.0f}s "
            f"({spool.size // 1024}KB) before Play")
        ext = 'mp4' if spool.mime == 'video/mp4' else 'ts'
        mime = spool.mime or MIME
        local_url = f"http://{ip}:{args.port}/video.{ext}"
        title = args.title or page_url
        meta = didl_vod(local_url, title, mime)
        handler = make_vod_handler(spool, tv=tv)
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: on-demand spooled HTTP server at {local_url} ({mime}, quality={args.quality})")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                            meta=meta, httpd=httpd, cleanups=cleanups)

    # 6. Continuous Live Stream Pipe (chunked MPEG-TS)
    else:
        remux = _ffmpeg_bin() if is_yt else None
        local_url = f"http://{ip}:{args.port}/live.ts"
        mime = "video/mp2t"
        title = args.title or f"LIVE: {page_url}"
        handler = make_handler(target, args.quality, sl_flags, extra_sl, tv=tv, remux=remux or "")
        httpd = ThreadingHTTPServer((ip, args.port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: live HTTP server at {local_url} (live-edge={args.live_edge}, quality={args.quality}"
            + (", remuxed with a clock" if remux else "") + ")")
        return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=False,
                            meta=None, httpd=httpd, cleanups=cleanups)
