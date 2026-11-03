"""Control server daemon handling HTTP requests from the browser extension."""

import collections
import html
import http.server
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict

from ..config import (
    _CAST_SNAP_FIELDS,
    _H264_MAXH,
    _PAGE_NOTE,
    _UPDATE,
    CAST_LOG,
    DAEMON_LOG,
    FROZEN,
    HELPER_VERSION,
    IS_WIN,
    NO_WINDOW,
    PIDFILE,
    PROXY_CTL_FILE,
    PROXY_ERR_FILE,
    PROXY_LOG,
    PROXY_NOLIVE_FILE,
    PROXY_SEEK_FILE,
    TOKEN_DIR,
    TOKEN_FILE,
    VERSION_URL,
    YTDLP_STAMP,
)
from ..core.logging import LogManager
from ..core.engine import (
    _classify_source,
    _declares_drm,
    _headers_list_to_map,
    _proto_target,
    _quality_rank,
    _safe_quality,
    _source_reachable,
    _write_header_config,
    _yt_codec_family,
    parse_replay_headers,
    probe_stream,
)
from ..drivers.cast import cast_quit
from ..servers import (
    _cf_get,
    _classify_stream,
    _hls_variants,
    _page_hls_ladder,
    _prefer_h264_codec,
    _resolve_sniffed_master,
    ThreadingHTTPServer,
)
from ..servers.hls_proxy import (
    _fetch_playlist,
    _kick_live,
    _kick_recording,
    _mpd_video_heights,
    _recording_among,
)
from ..utils import (
    _child_python,
    _empty_cast_state,
    _read_pidfile,
    _redact_url,
    _rotate_log_on_version_change,
    _safe_unlink,
    _streamlink_cmd,
    _write_pidfile,
    _ytdlp_cmd,
    clear_cast_state,
    kill_previous_proxy,
    load_cast_state,
    load_or_create_token,
    log,
    proxy_alive,
    save_cast_state,
    secure_token_file,
)
from .discovery import _refresh_devices, cached_devices, peek_device_by_host

_meta_cache = OrderedDict()
_META_CACHE_MAX = 64
_meta_lock = threading.Lock()

def _youtube_meta(url):
    """{title, author, qualities, matrix} for a YouTube VOD via yt-dlp (streamlink only sees 360p there).
    'qualities' is the flat height ladder the classic dropdown consumes; 'matrix' is the full
    resolution -> fps -> [codec/range/itag/bitrate] tree the cascading quality menu consumes. Returns
    None for a live stream or on failure, so stream_meta falls back to streamlink (live's own ladder)."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "")
    except Exception:
        return None
    if not isinstance(info, dict) or info.get("is_live"):
        return None
    tree = {}
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        if not (f.get("url") and f.get("protocol") == "https" and f.get("height")):
            continue
        rng = "HDR" if "HDR" in (f.get("dynamic_range") or "").upper() else "SDR"
        tree.setdefault(f["height"], {}).setdefault(int(f.get("fps") or 0), []).append(
            {"codec": _yt_codec_family(f.get("vcodec")), "range": rng,
             "itag": f["format_id"], "tbr": round((f.get("tbr") or 0) / 1000, 1)})
    cr = {"AV1": 2, "H.264": 1, "VP9": 0}
    matrix = []
    for h in sorted(tree, reverse=True):
        fpss = [{"fps": fp, "opts": sorted(tree[h][fp], key=lambda o: (-cr.get(o["codec"], 0), o["range"] != "SDR", -o["tbr"]))}
                for fp in sorted(tree[h], reverse=True)]
        matrix.append({"res": h, "fps": fpss})
    return {"title": (info.get("title") or "").strip(),
            "author": (info.get("uploader") or "").strip(),
            "qualities": [f"{r['res']}p" for r in matrix],
            "matrix": matrix}


def stream_meta(url):
    """One `streamlink --json` call: returns {title, author, qualities[]}.
    Cached per-url (~90s) so /qualities and the /cast title worker reuse it.
    Qualities are real renditions (best/worst aliases dropped), highest first.
    YouTube VODs are resolved with yt-dlp instead (streamlink caps them at 360p)."""
    now = time.time()
    with _meta_lock:
        c = _meta_cache.get(url)
        if c and now - c[0] < 90:
            return c[1]
    if "youtube.com" in url or "youtu.be" in url:
        ym = _youtube_meta(url)
        if ym is not None:
            with _meta_lock:
                _meta_cache[url] = (now, ym)
                _meta_cache.move_to_end(url)
                while len(_meta_cache) > _META_CACHE_MAX:
                    _meta_cache.popitem(last=False)
            return ym
    meta = {"title": "", "author": "", "qualities": []}
    try:
        out = subprocess.run(
            _streamlink_cmd("--json", "--", url),
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
        data = json.loads(out.stdout or "{}")
        md = data.get("metadata") or {}
        meta["title"] = (md.get("title") or "").strip()
        meta["author"] = (md.get("author") or "").strip()
        streams = data.get("streams") or {}
        qs = [q for q in streams
              if q not in ("best", "worst", "best-unfiltered", "worst-unfiltered")]
        qs.sort(key=_quality_rank, reverse=True)
        meta["qualities"] = qs
    except Exception:
        pass
    with _meta_lock:
        _meta_cache[url] = (now, meta)
        _meta_cache.move_to_end(url)
        while len(_meta_cache) > _META_CACHE_MAX:
            _meta_cache.popitem(last=False)   # evict oldest
    return meta


def fetch_stream_title(url):
    """Display string for the current stream (title, author), or ''."""
    m = stream_meta(url)
    title, author = m["title"], m["author"]
    if title and author and author.lower() not in title.lower():
        return f"{title} - {author}"
    return title or author




def _check_latest_version():
    """Best-effort background check of the published version manifest, so /ping can tell the extension
    whether a newer helper exists and the minimum extension that helper needs. Never raises; a failed
    or missing check leaves the cache empty and the extension falls back to its own version compare."""
    try:
        req = urllib.request.Request(VERSION_URL, headers={"User-Agent": f"streaming-lan-cast/{HELPER_VERSION}"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read(4096).decode("utf-8", "replace"))
        latest = str(data.get("helper", "")).strip()
        if re.match(r"^\d+\.\d+", latest):
            _UPDATE["latest"] = latest
            _UPDATE["min_ext"] = str(data.get("min_extension", "") or "").strip()
    except Exception:
        pass


def _update_check_loop():
    while True:
        _check_latest_version()
        time.sleep(6 * 3600)


def _refresh_ytdlp():
    """Upgrade the pip-managed yt-dlp, at most once a week. YouTube stops honouring the urls an
    out-of-date yt-dlp resolves: its CDN serves the first stretch of a VOD and then refuses every
    further range, so a cast dies part-way in. A helper installed months ago needs a newer yt-dlp
    than it shipped with. The frozen Windows build has no pip, and its bundled yt-dlp.exe is
    replaced by the installer on each release, so it sits this out."""
    if getattr(sys, "frozen", False) or not _ytdlp_cmd():
        return
    try:
        if time.time() - os.path.getmtime(YTDLP_STAMP) < 7 * 86400:
            return
    except OSError:
        pass
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        open(YTDLP_STAMP, "w").close()   # stamped before the attempt, so a failure waits its turn too
        def _ver():
            return subprocess.run(_ytdlp_cmd() + ["--version"], capture_output=True, text=True,
                                  timeout=30).stdout.strip()
        was = _ver()
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "yt-dlp"],
                       capture_output=True, text=True, timeout=300)
        now = _ver()
        log(f"yt-dlp {was} is current" if was == now else f"yt-dlp {was} -> {now}")
    except Exception as e:
        log(f"yt-dlp refresh skipped: {type(e).__name__}: {str(e)[:60]}")


def _refresh_ytdlp_loop():
    while True:
        _refresh_ytdlp()
        time.sleep(24 * 3600)


def serve_control(port, entrypoint=None):
    LogManager.setup(process_type="daemon")
    if entrypoint:
        self_script = os.path.abspath(entrypoint)
    elif os.path.exists(sys.argv[0]) and sys.argv[0].endswith(".py"):
        self_script = os.path.abspath(sys.argv[0])
    else:
        parent_helper = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "streaming-lan-cast-helper.py")
        if os.path.exists(parent_helper):
            self_script = parent_helper
        else:
            self_script = os.path.abspath(sys.argv[0])
    _rotate_log_on_version_change()   # a helper update starts a fresh log (old one -> LOGFILE.old)
    TOKEN = load_or_create_token()
    _tok_ok, _tok_detail = secure_token_file()
    log(f"token file: {TOKEN_FILE} ({_tok_detail})")
    if not _tok_ok:
        log(f"ABORT: token file is not owner-only ({_tok_detail}); fix its permissions "
            f"(chmod 600 {TOKEN_FILE}) and restart.")
        raise SystemExit(1)
    log(f"auth token loaded: {TOKEN[:4]}... (len {len(TOKEN)})")   # never log the full secret

    state = _empty_cast_state()  # current cast (for /status + relaunch)
    grace = {"until": 0.0}  # during a quality re-cast the proxy briefly looks dead; don't drop state then
    stopping = {"until": 0.0}  # during a clean Stop, report idle while --stop tears the proxy down (SOAP-then-kill)
    epoch = {"n": 0}           # bumped each (re)cast so a stale title worker can detect it's outdated
    _rec_cache = {}            # candidate set -> (recording url, when), so a repeat ask is free
    _rec_by_page = {}          # page url -> recording url, so a re-cast keeps offering the jump
    dvr_state = {"urls": [], "told": False}   # the current cast's recording, once the extension names one
    _state_lock = threading.Lock()  # serialize all state read-modify-write (ThreadingHTTPServer = parallel handlers)

    # recover an in-flight cast after a --serve restart (crash / code update / reboot of just the server)
    _saved = load_cast_state()
    _saved_grace = 0.0
    if _saved:
        try:
            _saved_grace = float(_saved.get("grace_until", 0) or 0)
        except (TypeError, ValueError):
            _saved_grace = 0.0
    if _saved and _saved.get("url") and (proxy_alive() or time.time() < _saved_grace):
        for k in state:
            if k in _saved:                       # round-trip explicit values, incl. device=""
                state[k] = _saved[k]
        grace["until"] = max(grace["until"], time.time() + 10)   # re-arm so first /status won't clear it
        log(f"recovered cast state: {state['name'] or state['device']} <- {state['url']}")
    else:
        clear_cast_state()   # stale state from a proxy that already exited

    def build_cast_args(u, d, qy, media, kind="dlna", cast=None, title="",
                        src_kind="", src_vod=False, src_ll=False, fallbacks=None, dvr=None,
                        dvr_start=-1.0, start_at=-1.0, dvr_back=0.0, dvr_window=0.0,
                        meta=False, thumb="", others=False, awake=True):
        """(url, device, quality, media, kind) -> proxy CLI argv. kind 'cast' targets a Chromecast
        (HLS + pychromecast); 'dlna' targets a UPnP renderer (MPEG-TS + SOAP). Replay headers are
        NOT here. They ride in the env (see launch). --managed = control server owns kill+pidfile."""
        extra = [u, ("--cast" if kind == "cast" else "--proxy"), "--low-latency", "--managed"]
        if d:
            extra += ["--tv", d]
        if qy and qy != "best":
            extra += ["--quality", qy]
        if media:
            extra += ["--media-url", media]
        if fallbacks:
            extra += ["--fallback-media", json.dumps(fallbacks[:4])]
        if ((dvr_back and dvr_back > 0) or (dvr_window and dvr_window > 0)) and not dvr:
            # Only where there is no recording to rewind into: that path is proven, this one replays
            # a live stream by asking its own numbering for earlier segments. A window with no
            # distance behind the edge is cast as that window, opening at its edge.
            if dvr_back and dvr_back > 0:
                extra += ["--dvr-back", str(dvr_back)]
            if dvr_window and dvr_window > 0:
                extra += ["--dvr-window", str(dvr_window)]
        if dvr:
            extra += ["--dvr-media", json.dumps(dvr[:4])]
            if dvr_start is not None and dvr_start >= 0:
                extra += ["--dvr-start", str(dvr_start)]
        elif start_at is not None and start_at >= 0:
            extra += ["--start-at", str(start_at)]
        if src_kind:                          # classifier's verdict -> proxy skips its own source probe
            extra += ["--src-kind", src_kind]
            if src_vod:
                extra += ["--src-vod"]
            if src_ll:
                extra += ["--src-ll"]
        if title:
            extra += ["--title", title]      # shown on the renderer instead of the raw URL
        if meta:
            extra += ["--meta"]
            if thumb.startswith(("http://", "https://")):
                extra += ["--thumb", thumb]
        if others:
            extra += ["--others"]
        if not awake:
            extra += ["--no-awake"]
        if kind == "cast" and cast:
            if cast.get("port"):
                extra += ["--cast-port", str(cast["port"])]
            if cast.get("uuid"):
                extra += ["--cast-uuid", cast["uuid"]]
            if cast.get("name"):
                extra += ["--cast-name", cast["name"]]
            if cast.get("model"):
                extra += ["--cast-model", cast["model"]]
        if kind == "dlna" and cast and cast.get("control_url"):
            extra += ["--dlna-control", cast["control_url"]]
        return extra

    def launch(extra, headers=None):
        # frozen build: re-invoke the exe itself (no separate python + script); script build:
        # run the current interpreter on this file. Replay headers ride in the environment
        # (SLC_HEADERS), not argv, so credentials stay out of /proc/<pid>/cmdline.
        cmd = ([sys.executable] + extra) if FROZEN else [_child_python(), self_script] + extra
        try:
            out = open(PROXY_LOG, "w")   # capture the proxy's [cast] logs (retries, restarts, stop reason)
        except OSError:
            out = subprocess.DEVNULL
        kw = dict(stdin=subprocess.DEVNULL, stdout=out,
                  stderr=subprocess.STDOUT, close_fds=True)
        if headers:
            env = os.environ.copy()
            env["SLC_HEADERS"] = "\n".join(headers)
            kw["env"] = env
        if IS_WIN:
            kw["creationflags"] = 0x00000008 | NO_WINDOW   # DETACHED_PROCESS | CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True                 # detach on macOS/Linux
        proc = subprocess.Popen(cmd, **kw)
        if out is not subprocess.DEVNULL:
            out.close()                  # child keeps its own dup; we don't need ours
        return proc

    def _spawn_proxy(extra, headers):
        """Stop the current proxy and start a new one, recording its pid SYNCHRONOUSLY so
        proxy_alive() is true the instant the cast is registered (no startup teardown race)."""
        kill_previous_proxy()
        proc = launch(extra, headers)
        _write_pidfile(proc.pid)
        return proc.pid

    def relaunch_current(u, d, qy, media, headers, kind="dlna", cast=None, title=""):
        """Re-cast the given stream at quality qy (snapshot args, not live state reads)."""
        return _spawn_proxy(build_cast_args(u, d, qy, media, kind, cast, title,
                                            dvr=dvr_state["urls"]), headers)

    class CtrlHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # no keep-alive: each request closes cleanly

        def log_message(self, *a):
            pass

        def _allow_origin(self):
            # echo ONLY a browser-extension origin (never "*"): lets the extension read
            # responses while blocking arbitrary web pages from reading them.
            o = self.headers.get("Origin", "")
            return o if (o.startswith("moz-extension://") or o.startswith("chrome-extension://")) else ""

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            ao = self._allow_origin()
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_OPTIONS(self):
            # CORS preflight: only extension origins are allowed; a web page's preflight
            # gets no CORS headers, so it can't send the X-LanCast-Token header at all.
            ao = self._allow_origin()
            self.send_response(204)
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Access-Control-Allow-Headers", "X-LanCast-Token, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _authed(self):
            if not secrets.compare_digest(self.headers.get("X-LanCast-Token", ""), TOKEN):
                self._json({"ok": False, "error": "unauthorized"}, 401)
                return False
            return True

        def _host_ok(self):
            # Defense-in-depth vs DNS rebinding: a rebound page becomes same-origin with this
            # loopback server, so only accept a loopback Host. The token is still the primary
            # gate; this rejects the rebinding class before dispatch. Port is ignored.
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            return True

        def do_GET(self):
            if not self._host_ok() or not self._authed():
                return
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            handler = {
                "/devices": self._devices,
                "/qualities": self._qualities,
                "/quality": self._quality,
                "/stop": self._stop,
                "/rewind": self._rewind,
                "/status": self._status,
                "/ping": self._ping,
                "/logs/tail": self._logs_tail,
            }.get(u.path)
            if handler:
                handler(q)
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            # /cast carries the captured request headers (incl. Cookie) in the POST body, not the
            # URL/query string, so credentials never land in a URL or access log (and the helper
            # forwards them to streamlink via env + a 0600 config file, never argv).
            if not self._host_ok() or not self._authed():
                return
            u = urllib.parse.urlparse(self.path)
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                length = 0
            if length > 262144:   # legit /cast bodies are a few KB; cap to bound memory
                self._json({"ok": False, "error": "request too large"}, 413)
                return
            body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
            q = urllib.parse.parse_qs(body)
            if u.path == "/cast":
                self._cast(q)
            elif u.path == "/qualities":       # POST so the page's Cookie (for reading its ladder) stays out of the URL
                self._qualities(q)
            elif u.path == "/recording":       # POST for the same reason: the candidates carry page headers
                self._recording(q)
            elif u.path == "/logs/config":
                self._logs_config(body)
            elif u.path == "/quit":
                self._quit(q)
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def _cast(self, q):
            url = (q.get("url", [""])[0]).strip()
            device = (q.get("device", [""])[0]).strip()   # chosen TV host/IP
            name = (q.get("name", [""])[0]).strip()        # friendly name (for status)
            title = (q.get("title", [""])[0]).strip()      # stream title (for status)
            quality = _safe_quality(q.get("quality", [""])[0])
            media = (q.get("media", [""])[0]).strip()      # a single sniffed media URL (fallback)
            medias_raw = (q.get("medias", [""])[0]).strip()  # all sniffed HLS URLs (JSON): understand + cast the master
            headers = parse_replay_headers(q.get("headers", [""])[0])
            media_probed = False
            medias = []                                    # sniffed sibling playlists (fallbacks for the proxy)
            src_kind, src_vod, src_ll = "", False, False   # the classifier's verdict -> the proxy skips re-probing
            if media and not (media.startswith("http://") or media.startswith("https://")):
                media = ""    # ignore a bogus media URL -> fall back to resolving the page
            # A player living on a browser-internal page (an extension-hosted viewer) has no fetchable
            # page url, but its sniffed media is castable all the same; the page url is then only
            # display context, and everything downstream that touches it already falls back.
            if not (url.startswith("http://") or url.startswith("https://") or media):
                self._json({"ok": False, "error": "invalid URL: " + url[:60]})
                return
            # Cast a rendition by its OWN url from the page's ladder (the extension reads it - inline, or
            # resolved in-page - so it's freshly minted). A numeric pick -> that height; "best"/no pick ->
            # the highest. This also avoids casting the sniffed VARIANT playlist, whose signed url some hosts
            # make single-use (a classify probe plus the proxy fetch would then 410) - see probe_media=False.
            # Empty (no ladder, e.g. a live cam) -> the sniffed path below still runs.
            picked_url = ""
            try:
                _lad = {int(k): v for k, v in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
            except Exception:
                _lad = {}
            if _lad:
                _qh = re.match(r"(\d+)", quality or "")
                _k = int(_qh.group(1)) if _qh else max(_lad)
                _cand = _lad.get(_k, "")
                if isinstance(_cand, str) and _cand.startswith(("http://", "https://")):
                    picked_url = _cand
            if medias_raw or picked_url:
                # General path: understand the sniffed HLS stream from its content and cast a media
                # (variant) playlist. When a quality was picked, try that quality's own url first, and fall
                # back to the sniffed (playing) quality if it can't be cast - so a stale/unavailable pick
                # never breaks casting.
                try:
                    medias = json.loads(medias_raw) if medias_raw else []
                except Exception:
                    medias = []
                medias = [m for m in medias if isinstance(m, str)] if isinstance(medias, list) else []
                hmap = _headers_list_to_map(headers)
                model = None
                if picked_url:
                    cand = _classify_stream([picked_url], hmap, probe_media=False)   # picked quality's own stream
                    if cand["source"] and cand["castable"]:
                        model = cand
                        log(f"control: quality {quality} -> its own stream")
                if model is None and medias:
                    model = _classify_stream(medias, hmap)          # fallback: the sniffed (playing) quality
                if model is not None:
                    if not model["source"] or not model["castable"]:
                        reason = model["reason"] or "unplayable"
                        log(f"control: cast rejected ({reason}) {_redact_url(model['source'])[:70]}")
                        _emsg = {"obfuscated": "this server hides the video inside images - try another server",
                                 "drm": "this stream is DRM-protected"}
                        self._json({"ok": False, "reason": reason,
                                    "error": _emsg.get(reason, f"stream not castable ({reason})")})
                        return
                    # Cast the MEDIA (variant) playlist, not the master. The receiver plays a bare media
                    # playlist reliably but fails to load a proxied master, even a single-variant one. The
                    # signed URLs are TTL-based (re-fetchable within the window), so casting the variant
                    # directly is safe. Pick the requested quality (or the highest); a live stream keeps its
                    # fresh chunklist below.
                    vs = model["variants"]
                    pick = next((v for v in vs if v["quality"] == quality), None) or (vs[0] if vs else None)
                    media = pick["url"] if pick else model["source"]
                    # A rendition taller than the TV's H.264 decoder cap (_H264_MAXH, ~1088) won't decode -
                    # a portrait / very-tall video hits this. Drop to the tallest rendition that fits. The
                    # page ladder is keyed by height, so pick the highest entry <= the cap and cast it.
                    if pick and pick.get("height", 0) > _H264_MAXH and pick.get("vcodec", "") in ("h264", ""):
                        try:
                            _lad = {int(k): u for k, u in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
                        except Exception:
                            _lad = {}
                        _fit = max((k for k in _lad if k <= _H264_MAXH and isinstance(_lad[k], str)
                                    and _lad[k].startswith(("http://", "https://"))), default=None)
                        if _fit is not None:
                            _alt = _classify_stream([_lad[_fit]], hmap, probe_media=False)
                            if _alt.get("source") and _alt.get("castable") and _alt.get("variants"):
                                model, pick = _alt, _alt["variants"][0]
                                media = pick["url"]
                                log(f"control: rendition too tall for the decoder -> {pick.get('height', 0)}p")
                    media_probed = True
                    # a LIVE stream: cast the fresh media the classifier chose, not a stale/wrong/AV1 variant
                    if model["live"] and model["source"]:
                        media = model["source"]
                    # The classifier already fetched + understood the source (HLS, live/VOD, low-latency),
                    # so hand the verdict to the proxy: it can skip re-fetching to re-probe (a slow, and on
                    # single-use hosts wasteful, second look at the same URL before the TV even loads).
                    src_kind = "hls"
                    src_vod = not model["live"]
                    src_ll = model["low_latency"]
            # ignore an in-flight proxy during a Stop window: it's being torn down, so a re-cast
            # should start a fresh one rather than be told it's "already" casting (empty target).
            if proxy_alive() and time.time() >= stopping["until"]:
                with _state_lock:
                    snap = {k: state[k] for k in _CAST_SNAP_FIELDS}
                self._json({"ok": True, "already": True, **snap})
                return
            if media and not media_probed:
                # single sniffed URL (older extension / a direct file): pre-flight it so a DRM/offline
                # stream fails fast with a clear message instead of leaving the TV black. Headers (Cookie)
                # reach the probe via a private 0600 --config file, not argv.
                hmap = _headers_list_to_map(headers)
                _k, _iv, _ctnr, _ll = _classify_source(media, hmap)
                if _k == "file":
                    src_kind = "file"
                    src_vod = True
                    src_ll = False
                    media_probed = True
                else:
                    cfg = _write_header_config(headers)
                    try:
                        ok, reason, detail = probe_stream(_proto_target(media), cfg)
                    finally:
                        _safe_unlink(cfg)
                    if _declares_drm(media, headers):
                        # streamlink's verdict aside (a probe that could not run passes): a stream that
                        # declares its own key delivery cannot play on the receiver.
                        ok, reason, detail = False, "drm", "the stream declares its own key delivery"
                    if not ok and reason == "unplayable" and _source_reachable(media, headers):
                        # streamlink's resolver can't open some CDN media playlists (fragmented-MP4, a
                        # .mp4/ path) that the cast's own reverse-proxy serves fine -> trust the proxy.
                        ok, reason, detail = True, "", ""
                    if not ok:
                        log(f"control: probe rejected ({reason}) {_redact_url(media)[:80]} -> {detail[:120]}")
                        self._json({"ok": False, "reason": reason, "error": detail})
                        return
            # pick the cast protocol: the way the popup chose, when the device is known to answer
            # that way; else the discovered device's own kind; default DLNA. For cast, carry the
            # device's connect details.
            kind = (q.get("kind", [""])[0]).strip().lower()
            dev = peek_device_by_host(device, kind)
            if dev and dev.get("kind"):
                kind = dev["kind"]
            if kind not in ("cast", "dlna"):
                kind = "dlna"
            cinfo = {}
            if kind == "cast":
                cinfo = {"port": (dev or {}).get("port", 8009), "uuid": (dev or {}).get("uuid", ""),
                         "name": (dev or {}).get("name", name), "model": (dev or {}).get("model", "")}
            elif kind == "dlna":
                # the control url discovery read off the renderer's own description. Sets serve that
                # description at different paths, so the proxy gets the url passed in directly
                cinfo = {"control_url": (dev or {}).get("control_url", ""), "name": (dev or {}).get("name", name)}
            # Sniffed sibling playlists ride along as fallbacks: a host that mints per-request
            # signatures can kill the chosen url between the classify fetch and the proxy's own,
            # while the stream the page itself is playing provably serves.
            _fb = [m for m in medias if m != media]
            # The recording of the ongoing broadcast, when the page has one. The extension resolves it
            # while the page plays and sends the answer here; the proxy then serves it at /dvr.m3u8, so
            # the cast can rewind across the whole stream while watching live stays on the edge.
            dvr_state["urls"], dvr_state["told"] = [], False
            _dvr_done = (q.get("dvrrec", [""])[0]).strip()
            if not _dvr_done.startswith(("http://", "https://")):
                _dvr_done = _rec_by_page.get(url, "")     # resolved on an earlier cast of this page
            if not _dvr_done.startswith(("http://", "https://")) and "kick.com" in url and kind == "cast":
                _dvr_done = _kick_recording(url, quality)  # the site names it, sniffed or not
            if _dvr_done.startswith(("http://", "https://")):
                dvr_state["urls"] = [_dvr_done]
                _rec_by_page[url] = _dvr_done
                while len(_rec_by_page) > 24:
                    _rec_by_page.pop(next(iter(_rec_by_page)))
            try:
                _dvr_start = float((q.get("dvrstart", [""])[0]) or -1)
            except ValueError:
                _dvr_start = -1.0
            # Where the page's own player sits, for a source with no separate recording: a VOD casts
            # from there instead of from its beginning.
            try:
                _start_at = float((q.get("start", [""])[0]) or -1)
            except ValueError:
                _start_at = -1.0
            try:
                _dvr_back = max(0.0, float((q.get("behind", [""])[0]) or 0))   # how far behind its edge the page sits
            except ValueError:
                _dvr_back = 0.0
            try:
                _dvr_win = max(0.0, float((q.get("window", [""])[0]) or 0))    # and how much of it the source offers
            except ValueError:
                _dvr_win = 0.0
            _pg = (q.get("pg", [""])[0]).strip()
            if _pg:
                log(f"control: page reports live/behind/window {_pg[:40]}")
            # What the cast shows to the other devices on the network, and whether they can control it:
            # both off unless the extension's settings say otherwise.
            _meta = (q.get("meta", [""])[0]).strip() == "1"
            _thumb = (q.get("thumb", [""])[0]).strip()[:500]
            _others = (q.get("others", [""])[0]).strip() == "1"
            _awake = (q.get("awake", [""])[0]).strip() != "0"     # on unless the settings turn it off
            if _dvr_back > 0 or _dvr_win > 0:
                log(f"control: page sits {int(_dvr_back)}s behind its edge, window {_dvr_win / 3600:.1f}h")
            extra = build_cast_args(url, device, quality, media, kind, cinfo, title,
                                    src_kind, src_vod, src_ll, fallbacks=_fb,
                                    dvr=dvr_state["urls"], dvr_start=_dvr_start,
                                    start_at=_start_at, dvr_back=_dvr_back, dvr_window=_dvr_win,
                                    meta=_meta, thumb=_thumb, others=_others, awake=_awake)
            already, this_epoch = None, 0
            with _state_lock:
                if proxy_alive() and time.time() >= stopping["until"]:   # re-check atomically
                    already = {k: state[k] for k in _CAST_SNAP_FIELDS}
                else:
                    stopping["until"] = 0  # a fresh cast cancels any pending stop-suppression
                    _safe_unlink(PROXY_ERR_FILE)         # clear a stale expired-source flag from a prior cast
                    _safe_unlink(PROXY_NOLIVE_FILE)      # and a stale "no live edge" marker
                    _safe_unlink(PROXY_SEEK_FILE)        # and a stale "this one can be moved through"
                    _spawn_proxy(extra, headers)        # kill old (if any) + launch + record pid
                    epoch["n"] += 1
                    this_epoch = epoch["n"]
                    grace["until"] = time.time() + 10   # cover the child's startup window
                    state.update(url=url, device=device, name=name, title=title, quality=quality,
                                 media=media, headers=headers, epoch=this_epoch, kind=kind, cast=cinfo)
                    save_cast_state(state, grace["until"])
            if already is not None:
                self._json({"ok": True, "already": True, **already})
                return

            def _title_worker(u2, ep):
                t = fetch_stream_title(u2)
                with _state_lock:
                    if t and state.get("url") == u2 and state.get("epoch") == ep:  # still this cast
                        state["title"] = t
                        save_cast_state(state, grace["until"])
            threading.Thread(target=_title_worker, args=(url, this_epoch), daemon=True).start()

            log(f"control: cast {_redact_url(url)} -> {name or device or 'default'}")
            self._json({"ok": True, "url": url, "device": device, "name": name,
                        "title": title, "quality": quality})

        def _devices(self, q):
            if q.get("fresh", [""])[0] == "1":
                _refresh_devices()          # live scan -> drops powered-off devices
            self._json({"ok": True, "devices": cached_devices()})

        def _qualities(self, q):
            qurl = (q.get("url", [""])[0]).strip()
            raw_h = (q.get("h", [""])[0]).strip()          # sniffed source: list the master playlist's variants
            raw_urls = (q.get("urls", [""])[0]).strip()    # all HLS URLs the tab sniffed (the master is often one)
            if raw_h or raw_urls:
                try:
                    hmap = json.loads(raw_h) if raw_h else {}
                except Exception:
                    hmap = {}
                if not isinstance(hmap, dict):
                    hmap = {}
                try:
                    urls = json.loads(raw_urls) if raw_urls else []
                except Exception:
                    urls = []
                urls = [u for u in urls if isinstance(u, str)] if isinstance(urls, list) else []
                if not urls and qurl:
                    urls = [qurl]
                log("qualities: names=" + ", ".join(u.split("?")[0].rsplit("/", 1)[-1][:44] for u in urls[:24]))
                # A watch page can inline its whole rendition ladder ({height:url}); only the playing quality
                # is ever sniffed, so when the page supplied that ladder it is the authoritative list. Prefer
                # it and skip probing for a master: guessing/fetching master URLs the host doesn't serve is
                # wasted, slow work once the page has already told us every quality. A live cam room inlines
                # no ladder, so it still resolves the sniffed master for its variants.
                raw_lad = (q.get("ladder", [""])[0]).strip()
                try:
                    ladder = {int(k): v for k, v in (json.loads(raw_lad) or {}).items()} if raw_lad else {}
                except Exception:
                    ladder = {}
                by_h, vs = {}, []                          # height -> label, richest label kept
                if not ladder:
                    # A DASH manifest lists its heights itself, and guessing master-playlist siblings
                    # against one burns seconds of 404s. When the first url doesn't even claim to be an
                    # HLS playlist, one content probe decides the family before any guessing starts.
                    probed = {}
                    _first = urls[0] if urls else ""
                    if _first and not _first.split("?")[0].lower().endswith((".m3u8", ".m3u")):
                        probed[_first] = _fetch_playlist(_first, hmap)
                    if probed.get(_first) and "<MPD" in probed[_first]:
                        for hgt in _mpd_video_heights(probed[_first]):
                            by_h[hgt] = f"{hgt}p"
                    else:
                        _mu, vs, _t = _resolve_sniffed_master(urls, hmap)
                        for v in vs:
                            mm = re.match(r"(\d+)", v["quality"])
                            if mm:
                                by_h[int(mm.group(1))] = v["quality"]
                        if not by_h:
                            # no HLS among the urls; a DASH manifest later in the list still counts
                            for _u in urls:
                                _t2 = probed[_u] if _u in probed else _fetch_playlist(_u, hmap)
                                if _t2 and "<MPD" in _t2:
                                    for hgt in _mpd_video_heights(_t2):
                                        by_h[hgt] = f"{hgt}p"
                                    break
                for hgt in ladder:
                    by_h.setdefault(hgt, f"{hgt}p")
                quals = [by_h[hgt] for hgt in sorted(by_h, reverse=True)] or [v["quality"] for v in vs]
                log(f"qualities: sniffed n={len(urls)} hdrs={list(hmap)} -> {len(vs)}"
                    + (f" +page{sorted(ladder, reverse=True)}" if ladder else "")
                    + f" [ldiag={(q.get('ldiag', [''])[0])[:130]}]")
                self._json({"ok": True, "qualities": quals, "matrix": []})
                return
            m = stream_meta(qurl) if qurl else {"qualities": []}
            self._json({"ok": True, "qualities": m.get("qualities", []), "matrix": m.get("matrix", [])})

        def _recording(self, q):
            """Which of a tab's sniffed playlists is the recording of the broadcast it is playing, if
            any. Answered here rather than at cast time so the sniffer can ask while the page plays and
            the popup opens already knowing; the answer is cached per candidate set, since resolving it
            costs one fetch per candidate."""
            try:
                urls = json.loads((q.get("urls", [""])[0]).strip() or "[]")
            except Exception:
                urls = []
            urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))][:6]
            page = (q.get("page", [""])[0]).strip()
            if not urls:
                # Nothing sniffed yet; a Kick page still names its recording through the site's api.
                rec = _kick_recording(page, _safe_quality(q.get("quality", [""])[0])) if "kick.com" in page else ""
                self._json({"ok": True, "rec": rec, "live": _kick_live(page)})
                return
            try:
                hmap = json.loads((q.get("h", [""])[0]).strip() or "{}")
            except Exception:
                hmap = {}
            if not isinstance(hmap, dict):
                hmap = {}
            key = _safe_quality(q.get("quality", [""])[0]) + "\n" + "\n".join(sorted(urls))
            hit = _rec_cache.get(key)
            if hit and time.time() - hit[1] < 300:
                self._json({"ok": True, "rec": hit[0], "live": _kick_live(page)})
                return
            rec = _recording_among(urls, lambda u: _fetch_playlist(u, hmap),
                                   _safe_quality(q.get("quality", [""])[0]))
            if not rec and "kick.com" in page:
                rec = _kick_recording(page, _safe_quality(q.get("quality", [""])[0]))
            _rec_cache[key] = (rec, time.time())
            while len(_rec_cache) > 24:
                _rec_cache.pop(next(iter(_rec_cache)))
            log(f"recording: {'resolved' if rec else 'none'} among {len(urls)} sniffed playlist(s)")
            # Whether the broadcast is still running travels with the answer, so a page that is
            # showing its recording still gets its live edge offered.
            self._json({"ok": True, "rec": rec, "live": _kick_live(page)})

        def _rewind(self, q):
            # Switch the running cast between the live edge and the recording. Written for the proxy
            # to pick up on its next tick: the swap is one player load inside the cast that is already
            # running, so neither a relaunch nor a fresh page resolve has to happen first.
            with _state_lock:
                active = proxy_alive() and state.get("url") and state.get("kind") == "cast"
                has_dvr = bool(dvr_state["urls"])
            if not active:
                self._json({"ok": False, "error": "not casting"})
                return
            if (q.get("live", [""])[0]).strip():
                req = {"go": "live"}
            elif (q.get("behind", [""])[0]).strip() and os.path.exists(PROXY_SEEK_FILE):
                try:
                    b = max(0.0, float((q.get("behind", ["0"])[0]) or 0))
                except ValueError:
                    b = 0.0
                req = {"go": "behind", "behind": b}
            elif (q.get("seek", [""])[0]).strip() and os.path.exists(PROXY_SEEK_FILE):
                # Move within what this cast is already playing. A recording is a source to switch to;
                # this is the same source at another moment, which is all a cast carrying its own
                # timeline needs to be asked for.
                try:
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                except ValueError:
                    t = 0.0
                req = {"go": "seek", "t": t}
            elif has_dvr:
                try:
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                except ValueError:
                    t = 0.0
                req = {"go": "dvr", "t": t}
            else:
                self._json({"ok": False, "error": "no recording for this cast"})
                return
            try:
                with open(PROXY_CTL_FILE, "w", encoding="utf-8") as f:
                    json.dump(req, f)
            except OSError as e:
                self._json({"ok": False, "error": f"ctl write failed: {e}"})
                return
            log(f"control: rewind -> {req}")
            self._json({"ok": True, **req})

        def _relaunch_locked(self, **changes):
            """Apply state changes and re-cast the current stream (caller holds _state_lock).
            Returns the response dict. Used by /quality."""
            if not state["url"]:
                state.update(changes)
                return {"ok": True, "casting": False}
            state.update(changes)
            u2, d2 = state["url"], state["device"]
            m2, h2 = state["media"], state["headers"]
            k2, c2 = state.get("kind", "dlna"), state.get("cast") or {}
            t2 = state.get("title", "")
            epoch["n"] += 1
            state["epoch"] = epoch["n"]
            grace["until"] = time.time() + 10        # tolerate the brief proxy gap during relaunch
            save_cast_state(state, grace["until"])
            relaunch_current(u2, d2, state["quality"], m2, h2, k2, c2, t2)
            return {"ok": True, "casting": True}

        def _quality(self, q):
            val = _safe_quality(q.get("value", [""])[0])
            with _state_lock:
                if state["url"] and val == state["quality"]:
                    resp = {"ok": True, "quality": val, "casting": True, "unchanged": True}  # no-op
                else:
                    resp = self._relaunch_locked(quality=val)
                resp["quality"] = val
            self._json(resp)

        def _stop(self, q):
            _safe_unlink(PROXY_ERR_FILE)   # the cast is over: clear any expired-source flag so /status stops reporting it
            with _state_lock:
                dev = state.get("device") or ""               # the casting TV, capture before clearing
                kind = state.get("kind", "dlna")
                cinfo = state.get("cast") or {}
                pid = _read_pidfile()                          # the EXACT proxy to stop
                state.update(_empty_cast_state())
                grace["until"] = 0                            # cancel any in-flight recast grace
                clear_cast_state()
                # Report idle right away (so /status can't flip the popup back to "casting"),
                # but let --stop tear the proxy down CLEANLY: tell the TV to stop first (SOAP for
                # DLNA, quit-app for cast), then kill the proxy. --kill-pid so a slow stop can't
                # later kill a DIFFERENT proxy that a quick re-cast started.
                stopping["until"] = time.time() + 6
                argv = ["--stop"]
                if dev:
                    argv += ["--tv", dev]
                if kind == "cast":
                    argv += ["--cast"]
                    if cinfo.get("port"):
                        argv += ["--cast-port", str(cinfo["port"])]
                    if cinfo.get("uuid"):
                        argv += ["--cast-uuid", cinfo["uuid"]]
                    if cinfo.get("name"):
                        argv += ["--cast-name", cinfo["name"]]
                    if cinfo.get("model"):
                        argv += ["--cast-model", cinfo["model"]]
                if kind == "dlna" and cinfo.get("control_url"):
                    argv += ["--dlna-control", cinfo["control_url"]]
                if pid is not None:
                    argv += ["--kill-pid", str(pid)]
                launch(argv)
            self._json({"ok": True, "stopped": True})

        def _status(self, q):
            with _state_lock:
                now = time.time()
                if now < stopping["until"]:
                    # a clean Stop is in progress: report idle and leave the proxy alone so
                    # --stop can do SOAP-then-kill without the TV erroring on a cut stream.
                    alive = False
                    snap = {k: _empty_cast_state()[k] for k in _CAST_SNAP_FIELDS}
                else:
                    alive = proxy_alive() or now < grace["until"]   # grace: re-cast in flight
                    # orphan reconcile: a live proxy we have no target for (state lost across a
                    # --serve restart/crash) can't be represented -> stop it and report idle,
                    # instead of a phantom "casting to nowhere". The grace check keeps a legit
                    # quality re-cast (url still set) from tripping this.
                    if alive and not state.get("url") and now >= grace["until"]:
                        kill_previous_proxy()
                        try:
                            os.remove(PIDFILE)
                        except OSError:
                            pass
                        alive = False
                    if not alive:
                        state.update(_empty_cast_state())
                        clear_cast_state()
                    snap = {k: state[k] for k in _CAST_SNAP_FIELDS}
            # a fatal proxy error (the source url expired: 410/403) written by the running proxy: surface it
            # so the popup can tell the user the stream expired and to reload the page.
            perror = None
            try:
                with open(PROXY_ERR_FILE, encoding="utf-8") as _ef:
                    _pe = json.load(_ef)
                if time.time() - _pe.get("ts", 0) < 90:
                    perror = _pe.get("code", 410)
            except Exception:
                pass
            _nolive = os.path.exists(PROXY_NOLIVE_FILE)
            _seekable = ""
            try:
                with open(PROXY_SEEK_FILE, encoding="utf-8") as _sf:
                    _seekable = (_sf.read(16) or "vod").strip()
            except OSError:
                _seekable = ""
            _dvr_on = bool(alive and dvr_state["urls"])
            if _dvr_on and not dvr_state.get("told"):
                dvr_state["told"] = True
                log("control: offering rewind to the popup (recording resolved)")
            self._json({"ok": True, "casting": alive, **snap,
                        **({"perror": perror} if perror else {}),
                        **({"dvr": True} if _dvr_on else {}),
                        **({"nolive": True} if (alive and _nolive) else {}),
                        **({"seekable": _seekable} if (alive and _seekable) else {})})

        def _ping(self, q):
            # The popup reports what the page's own player says each time it reads it, so the
            # point it offers can be followed in the log; only a changed report is written.
            _pg = (q.get("pg", [""])[0]).strip()
            if _pg and _pg != _PAGE_NOTE["last"]:
                _PAGE_NOTE["last"] = _pg
                log(f"control: page reports live/behind/window {_pg[:90]}")
            resp = {"ok": True, "pong": True, "version": HELPER_VERSION}
            if _UPDATE["latest"]:
                resp["latest"] = _UPDATE["latest"]
                if _UPDATE["min_ext"]:
                    resp["min_ext"] = _UPDATE["min_ext"]
            self._json(resp)

        def _logs_tail(self, q):
            try:
                lines_count = max(1, min(500, int(q.get("lines", ["50"])[0])))
            except (ValueError, TypeError):
                lines_count = 50
            src = (q.get("source", ["memory"])[0] or "memory").lower()
            if src == "cast":
                lines = LogManager.read_file_tail(CAST_LOG, lines_count)
            elif src == "daemon":
                lines = LogManager.read_file_tail(DAEMON_LOG, lines_count)
            else:
                lines = LogManager.get_tail(lines_count)
            self._json({"ok": True, "source": src, "lines": lines, "count": len(lines)})

        def _logs_config(self, body):
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    data = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) else v for k, v in data.items()}
            level = data.get("level")
            subsystems = data.get("subsystems", {})
            if level:
                LogManager.set_level(str(level))
            if isinstance(subsystems, dict):
                for sub, lvl in subsystems.items():
                    LogManager.set_level(str(lvl), str(sub))
            self._json({"ok": True, "level": LogManager.get_level()})

        def _quit(self, q):
            # Graceful self-shutdown so an installer can replace our exe without killing us from
            # outside. A running exe stays locked, and a per-user installer's taskkill can't reach
            # a helper that happens to run elevated. A process can always end itself, though, so a
            # token-gated loopback call frees the file even when an external kill would be denied.
            self._json({"ok": True, "quitting": True})
            def _shutdown():
                time.sleep(0.3)   # let the response flush before the process dies
                try:
                    with _state_lock:
                        kind = state.get("kind", "dlna")
                        cinfo = state.get("cast") or {}
                        dev = state.get("device") or ""
                        state.update(_empty_cast_state())
                        clear_cast_state()
                    if kind == "cast" and dev:
                        cast_quit(dev, cinfo.get("port"), cinfo.get("uuid"),
                                  cinfo.get("model"), cinfo.get("name"))
                    kill_previous_proxy()   # stop the detached cast child so it frees the exe too
                    _safe_unlink(PIDFILE)
                except Exception:
                    pass
                os._exit(0)
            threading.Thread(target=_shutdown, daemon=True).start()

    def _dev_loop():
        while True:
            try:
                _refresh_devices()
            except Exception:
                pass
            time.sleep(25)
    threading.Thread(target=_dev_loop, daemon=True).start()

    threading.Thread(target=_update_check_loop, daemon=True).start()   # keeps /ping's latest/min_ext fresh
    threading.Thread(target=_refresh_ytdlp_loop, daemon=True).start()  # keeps YouTube resolves working
    httpd = ThreadingHTTPServer(("127.0.0.1", port), CtrlHandler)
    log(f"control server on http://127.0.0.1:{port}  (/cast?url=  /stop  /ping  /devices)")
    httpd.serve_forever()

