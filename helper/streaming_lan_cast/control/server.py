"""Control server daemon handling HTTP requests from the browser extension."""

import html
import http.server
import json
import logging
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from ..config import (
    CAST_LOG,
    DAEMON_LOG,
    HELPER_VERSION,
    NO_WINDOW,
    PIDFILE,
    PLAYLIST_FILE,
    PROXY_CTL_FILE,
    PROXY_ERR_FILE,
    PROXY_LINK_FILE,
    PROXY_LOG,
    SOURCE_FILE,
    TOKEN_DIR,
    TOKEN_FILE,
    VERSION_URL,
    YTDLP_STAMP,
    _PAGE_NOTE,
    _UPDATE,
)
from ..core.engine import (
    _headers_list_to_map,
    _safe_quality,
    parse_replay_headers,
    probe_stream,
)
from ..core.enums import TransportProtocol
from ..core.lifecycle import AppLifecycle
from ..core.logging import LogManager
from ..core.platform import PLATFORM
from ..core.profile import DeviceProfileRegistry
from ..core.session import DeviceCaps
from ..core.tuning import (
    build_options_schema,
    delete_tuning_combo,
    extract_site_domain,
    get_attempts,
    get_tuning_combo,
    record_attempt,
    save_tuning_combo,
    tuning_key,
)
from ..drivers.cast import cast_quit
from ..drivers.dlna import _dlna_control_for
from ..drivers.player import NullPlayer, create_player
from ..core.session_record import (
    clear_session,
    load_failed_cast,
    load_last_cast,
    read_session,
    save_failed_cast,
    save_last_cast,
    write_session,
)
from ..resolvers.registry import ResolverRegistry
from ..core.source import Rendition, Source
from ..media.probe import media_signature, probe as probe_source
from ..media.renditions import choose
from ..servers import (
    ThreadingHTTPServer,
)
from ..servers.screen_server import ScreenIngestHub
from ..utils import (
    _ffmpeg_bin,
    _pid_is_proxy,
    _read_pidfile,
    _redact_url,
    _rotate_log_on_version_change,
    _safe_unlink,
    _ytdlp_cmd,
    clear_cast_state,
    ensure_runtime_path,
    kill_previous_proxy,
    load_cast_state,
    load_or_create_token,
    log,
    proxy_alive,
    save_cast_state,
    secure_token_file,
)
from ..utils.network import extract_page_media_sources, normalize_media_url
from .discovery import _refresh_devices, cached_devices, peek_device_by_host
from .launcher import (
    build_cast_args,
    launch_proxy,
    launch_stop,
    spawn_proxy,
)
from .qualities import (
    describe_stream,
    fetch_stream_title,
    resolve_qualities,
    resolve_recording,
    stream_meta,
)
from .state import CastStateManager

_SHUTDOWN_EVENT = threading.Event()


from .updater import (
    _ACTIVITY,
    UPDATE_IDLE_SECS,
    check_latest_version,
    get_auto_update_setting,
    get_update_state,
    install_update,
    note_update_outcome,
    record_activity,
    set_auto_update_setting,
    update_check_loop,
    update_ready,
    _self_update_blocker,
)

def _check_latest_version() -> None:
    check_latest_version()


def _update_check_loop(is_idle: Optional[Any] = None, shutdown_event: Optional[threading.Event] = None) -> None:
    if isinstance(is_idle, threading.Event) and shutdown_event is None:
        shutdown_event = is_idle
        is_idle = None
    event = shutdown_event or _SHUTDOWN_EVENT
    every = float(os.environ.get("SLC_UPDATE_EVERY") or 6 * 3600)
    while not event.is_set():
        _check_latest_version()
        deadline = time.monotonic() + every
        while not event.is_set():
            if is_idle is not None:
                from .updater import _maybe_self_update
                _maybe_self_update(is_idle)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sleep_duration = min(300.0, left)
            if event.wait(timeout=sleep_duration):
                return


def _lower_quality(snap: Dict[str, Any]) -> Tuple[str, str, str]:
    """The quality one step below the cast's, as (label, media url, now_label), from the page's ladder
    when the cast has one, else from the renditions the resolver lists for the page; ('', '', now)
    when there is none below. The label a 'best' cast plays is the top of that list."""
    cur = snap.get("quality") or "best"
    lad = snap.get("ladder") or {}
    if lad:
        hs = sorted((int(k) for k in lad if str(k).isdigit()), reverse=True)
        m = re.match(r"(\d+)", cur)
        curh = int(m.group(1)) if m else (hs[0] if hs else 0)
        lower = [h for h in hs if h < curh]
        return (f"{lower[0]}p", lad[str(lower[0])], f"{curh}p") if lower else ("", "", f"{curh}p")
    if snap.get("media_url") or snap.get("media"):
        return "", "", cur          # one fixed rendition, nothing below it to pick
    quals = [str(x) for x in (stream_meta(snap["url"]).get("qualities") or [])]   # highest first
    if not quals:
        return "", "", cur
    at = quals.index(cur) if cur in quals else 0
    now = quals[at]
    return (quals[at + 1], "", now) if at + 1 < len(quals) else ("", "", now)


# Control endpoints that resolve pages or fetch from the internet (directly or by starting a cast worker).
_NET_PATHS = frozenset({
    "/cast", "/append", "/tune", "/options", "/qualities", "/recording",
    "/describe", "/retry", "/cast/retry", "/stream", "/preview", "/preview/plan",
})


def _refresh_ytdlp() -> None:
    """Upgrade pip-managed yt-dlp at most once a week on standard Python environments."""
    if getattr(sys, "frozen", False) or not _ytdlp_cmd():
        return
    from ..utils.vpn import vpn_status
    if not vpn_status()[0]:
        log("yt-dlp refresh skipped: VPN down")
        return
    try:
        if time.time() - os.path.getmtime(YTDLP_STAMP) < 7 * 86400:
            return
    except OSError:
        pass
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        open(YTDLP_STAMP, "w").close()

        def _ver():
            return subprocess.run(
                _ytdlp_cmd() + ["--version"],
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout.strip()

        was = _ver()
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "yt-dlp"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        now = _ver()
        log(f"yt-dlp {was} is current" if was == now else f"yt-dlp {was} -> {now}")
    except Exception as e:
        log(f"yt-dlp refresh skipped: {type(e).__name__}: {str(e)[:60]}")


def _refresh_ytdlp_loop(shutdown_event: Optional[threading.Event] = None) -> None:
    event = shutdown_event or _SHUTDOWN_EVENT
    while not event.is_set():
        _refresh_ytdlp()
        if event.wait(timeout=24 * 3600):
            break


# The Source the last cast was chosen from, so a quality change or a re-cast chooses again from the
# same renditions instead of the worker rediscovering the master from one variant's URL.
last_src = {"url": "", "src": None, "primary_src": None, "source_idx": 0, "caps": None, "from_page": False, "params": {}, "quality": "best"}
_options_cache: Dict[str, Tuple[Any, float]] = {}


def _refuse_locked(handler, device):
    """Answer 409 and return True when casting is locked to another device (control/device_lock.py)."""
    from .device_lock import refuse
    why = refuse(device)
    if not why:
        return False
    log(f"control: refused a cast to {device}: {why}", logging.WARNING)
    handler._json({"ok": False, "reason": "device_locked", "error": why}, 409)
    return True


def serve_control(port: int, entrypoint: Optional[str] = None) -> None:
    """Start localhost HTTP control server daemon for the browser extension."""
    _SHUTDOWN_EVENT.clear()
    ensure_runtime_path()
    AppLifecycle.bootstrap(process_type="daemon", require_token=True)
    note_update_outcome()

    if entrypoint:
        self_script = os.path.abspath(entrypoint)
    elif (
        os.path.exists(sys.argv[0])
        and sys.argv[0].endswith(".py")
        and os.path.basename(sys.argv[0]) != "cli.py"
        and os.path.basename(os.path.dirname(os.path.abspath(sys.argv[0]))) != "streaming_lan_cast"
    ):
        self_script = os.path.abspath(sys.argv[0])
    else:
        parent_helper = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "streaming-lan-cast-helper.py",
        )
        self_script = parent_helper if os.path.exists(parent_helper) else os.path.abspath(sys.argv[0])

    TOKEN = load_or_create_token()
    log(f"auth token loaded: {TOKEN[:4]}... (len {len(TOKEN)})")

    state_mgr = CastStateManager()
    screen_hub = ScreenIngestHub()

    # Recover an in-flight cast across server restart
    _saved = load_cast_state()
    if _saved and _saved.get("url") and (proxy_alive() or time.time() < float(_saved.get("grace_until", 0) or 0)):
        state_mgr.update_session(
            url=_saved.get("url", ""),
            device=_saved.get("device", ""),
            name=_saved.get("name", ""),
            title=_saved.get("title", ""),
            quality=_saved.get("quality", "best"),
            kind=TransportProtocol.from_str(_saved.get("kind", "dlna")),
            media_url=_saved.get("media_url", ""),
            cast_uuid=_saved.get("cast", {}).get("uuid") if isinstance(_saved.get("cast"), dict) else None,
            cast_port=_saved.get("cast", {}).get("port", 8009) if isinstance(_saved.get("cast"), dict) else 8009,
            cast_model=_saved.get("cast", {}).get("model", "") if isinstance(_saved.get("cast"), dict) else "",
            cast_name=_saved.get("cast", {}).get("name", "") if isinstance(_saved.get("cast"), dict) else "",
            headers=_saved.get("headers"),
            strategy=_saved.get("strategy", ""),
        )
        state_mgr.set_grace(10.0)
        log(f"recovered cast state: {state_mgr.state.name or state_mgr.state.device} <- {state_mgr.state.url}")
    else:
        clear_cast_state()

    # The Source the last cast was chosen from, so a quality change or a re-cast chooses again from the
    # same renditions instead of the worker rediscovering the master from one variant's URL.
    last_src.clear()
    last_src.update(url="", src=None, primary_src=None, source_idx=0, caps=None, from_page=False, params={})

    def _finalize_and_record_previous_attempt(site_or_url: str, device: str, wait_s: float = 3.0):
        if not site_or_url or not device:
            return
        t_end = time.time() + wait_s
        snap = read_session()
        while time.time() < t_end:
            if snap and snap.get("result") in ("stopped", "failed", "stalled", "unknown"):
                break
            if not proxy_alive():
                time.sleep(0.1)
                snap = read_session()
                break
            time.sleep(0.1)
            snap = read_session()

        if not snap:
            return

        if snap.get("result") == "starting":
            snap["result"] = "failed"
            snap["evidence"] = "stopped before playback started"
        elif snap.get("result") == "playing":
            snap["result"] = "stopped"
            adv = (snap.get("metrics") or {}).get("t", 0.0)
            mb = (snap.get("metrics") or {}).get("bytes_served", 0) / 1048576
            snap["evidence"] = f"stopped after {int(adv)}s, {mb:.1f} MB served"

        if snap.get("result") in ("failed", "stalled"):
            last = load_last_cast()
            if last:
                ev = snap.get("evidence") or snap.get("result") or "stopped before playback started"
                save_failed_cast(last, reason=snap.get("result", "failed"), error=ev)
                log(f"control: [CAST FAILED] {snap.get('result')}: {ev}. Retry directly with: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.WARNING)

        record_attempt(site_or_url, device, snap)

    def _handoff(url, src, caps, quality, from_page, params=None, pinned_by=""):
        """Choose the rendition to cast from src for quality and hand the Source to the worker
        (SOURCE_FILE: owner-only, without headers, which reach the worker by their own channel).
        Returns (target URL, quality as cast)."""
        target, choice = src.url, None
        if src.is_master:
            choice = choose(src, caps, quality)
            log(f"control: rendition {choice.describe()} of {len(src.renditions)} offered "
                f"({', '.join(r.quality for r in src.renditions)}) for quality {quality}"
                + (" [FORCED]" if choice.forced else ""),
                logging.WARNING if choice.forced else logging.INFO)
            if choice.rendition:
                target, quality = choice.rendition.url, choice.rendition.quality
        elif quality not in ("", "best") and not from_page:
            log(f"control: no rendition list for this stream; casting the sniffed playlist as is "
                f"(quality {quality} can't be applied)", logging.WARNING)
        if src.protocol == "hls" and (src.is_live or src.separate_audio):
            # a live stream or separate-audio HLS master must stay on the master/playing_url
            # so audio groups and query params aren't lost
            target = src.playing_url or src.url
        if from_page and getattr(getattr(src, "timeline", None), "kind", "") == "unknown":
            src.timeline = Timeline(kind="vod", duration=src.timeline.duration)
        d = src.to_dict()
        d["auth"]["headers"] = {}
        payload = {"source": d, "target": target, "quality": quality, "params": dict(params or {}),
                   "rendition": choice.rendition.label if choice and choice.rendition else "",
                   "forced": bool(choice and choice.forced),
                   "pinned_by": pinned_by}
        try:
            fd = os.open(SOURCE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except OSError as e:
            log(f"control: couldn't hand the source to the worker ({e}); it will probe on its own")
            return target, quality, False
        last_src.update(url=url, src=src, primary_src=last_src.get("primary_src") or src, caps=caps, from_page=from_page, params=dict(params or {}), quality=quality)
        return target, quality, True

    def relaunch_current(
        u, d, qy, media, headers, kind="dlna", cast=None, title="",
        profile="", strategy="", force_hls=False, start_at=-1.0, params=None, pinned_by="",
        hold=False, queue_mode="",
    ):
        # record previous attempt before replacing
        _finalize_and_record_previous_attempt(u, d, wait_s=2.0)
        if not profile and u == state_mgr.state.url and state_mgr.state.profile:
            profile = state_mgr.state.profile    # a re-cast keeps the profile the cast started with
            log(f"control: re-cast keeps the profile '{profile}'", logging.DEBUG)

        # re-choose from the last cast's Source when it's the same page (tuned params replace the last ones)
        source_file = ""
        effective_params = dict(params if params is not None else (last_src.get("params") or {}))
        if last_src["src"] is not None and last_src["url"] == u:
            cur_src = last_src["src"]
            rends = getattr(cur_src, "renditions", None) or []
            res_name = getattr(cur_src, "resolver", "") or ""
            needs_reresolve = False
            if res_name.startswith("youtube-live") and qy != last_src.get("quality", "best"):
                needs_reresolve = True
            elif qy and qy not in ("", "best"):
                if qy.startswith("itag:"):
                    needs_reresolve = not any(r.id == qy for r in rends)
                elif not getattr(cur_src, "is_master", False) and res_name.startswith("youtube"):
                    needs_reresolve = not any(r.quality == qy or r.id == qy for r in rends)
            if needs_reresolve:
                try:
                    hmap_rr = _headers_list_to_map(headers) if isinstance(headers, list) else (dict(headers) if isinstance(headers, dict) else {})
                    resolved = ResolverRegistry.resolve(u, hmap=hmap_rr, caps=last_src["caps"], quality=qy or "best")
                    if resolved:
                        cur_src = resolved[0]
                        last_src["src"] = cur_src
                        last_src["primary_src"] = cur_src
                except Exception as e_rr:
                    log(f"control: quality re-resolve failed for {qy}: {e_rr}", logging.DEBUG)
            media, qy, ok = _handoff(u, cur_src, last_src["caps"], qy, last_src["from_page"],
                                     effective_params,
                                     pinned_by=pinned_by)
            if ok:
                source_file = SOURCE_FILE
                state_mgr.state.media_url = media
        last_src["params"] = effective_params
        extra = build_cast_args(
            url=u,
            device=d,
            quality=qy,
            media="" if source_file else media,
            source_file=source_file,
            kind=kind,
            cast_info=cast,
            title=title,
            headers=headers,
            others=bool(last_src.get("others")),
            awake=True,
            meta=True,
            profile=profile,
            strategy=strategy,
            force_hls=force_hls,
            start_at=start_at if start_at >= 0 else None,
            params=effective_params,
            pinned_by=pinned_by,
            hold=hold,
            queue_mode=queue_mode,
        )
        spawn_proxy(extra, headers=headers, self_script=self_script)

    def _relaunch_playlist_track(item, target_idx):
        from ..core.playlist import AppendedPlaylist
        saved_items = list(state_mgr.playlist.items)
        saved_mode = state_mgr.state.queue_mode
        saved_snap = list(state_mgr.state.playlist)
        saved_count = state_mgr.state.playlist_count
        t_url = item.url or item.media_url
        t_media = item.media_url or ""
        t_title = item.title or f"Track {target_idx + 1}"
        t_hdrs = [f"{k}={v}" for k, v in (item.headers or {}).items()]
        cast_info = peek_device_by_host(state_mgr.state.device) if state_mgr.state.device else None
        relaunch_current(
            t_url,
            state_mgr.state.device,
            state_mgr.state.quality,
            t_media,
            t_hdrs,
            state_mgr.state.kind.value,
            cast=cast_info,
            title=t_title,
            profile=state_mgr.state.profile,
            strategy=state_mgr.state.strategy,
            queue_mode=saved_mode,
        )
        state_mgr.playlist = AppendedPlaylist()
        for it in saved_items:
            state_mgr.playlist.append(it)
        state_mgr.state.url = t_url
        state_mgr.state.title = t_title
        state_mgr.state.media_url = t_media
        state_mgr.state.playlist_count = saved_count
        state_mgr.state.playlist = saved_snap
        state_mgr.state.queue_mode = saved_mode
        state_mgr.state.current_track = target_idx
        state_mgr.state.current_track_title = t_title
        save_cast_state(state_mgr.state.to_dict())

    class RequestHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def log_error(self, format, *args):
            try:
                log(f"control: HTTP error: {format % args}")
            except Exception:
                pass

        def _allow_origin(self):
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
            ao = self._allow_origin()
            self.send_response(204)
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Access-Control-Allow-Headers", "X-LanCast-Token, Content-Type, Range")
                self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, DELETE, OPTIONS")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self):
            try:
                if not self._host_ok() or not self._authed():
                    return
                u = urllib.parse.urlparse(self.path)
                if not self._vpn_gate(u.path):
                    return
                q = urllib.parse.parse_qs(u.query)
                if u.path in ("/stream", "/preview"):
                    self._stream(q)
                elif self._dispatch_preview_get(u.path):
                    return
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
            except Exception as e:
                log(f"control: unhandled error in HEAD {self.path}: {e}")
                try:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except Exception:
                    pass

        def _authed(self):
            tok = self.headers.get("X-LanCast-Token", "")
            if not tok:
                try:
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    tok = q.get("token", [""])[0]
                except Exception:
                    tok = ""
            if not secrets.compare_digest(tok, TOKEN):
                self._json({"ok": False, "error": "unauthorized"}, 401)
                return False
            return True

        def _host_ok(self):
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            return True

        def _vpn_gate(self, path):
            """VPN-only policy: requests that resolve or fetch from the internet are refused while the VPN
            isn't carrying traffic. Device control on the LAN (/stop, /status, /devices...) still works."""
            is_preview_net = path.startswith("/preview/") and not path.endswith("/close")
            if path not in _NET_PATHS and not is_preview_net:
                return True
            from ..utils.vpn import vpn_status
            ok, detail = vpn_status()
            if ok:
                return True
            log(f"control: refused {path}: VPN down ({detail})", logging.WARNING)
            self._json({"ok": False, "reason": "vpn_down",
                        "error": f"VPN is off ({detail}). Turn the VPN on and try again."}, 503)
            return False

        def do_GET(self):
            try:
                if not self._host_ok() or not self._authed():
                    return
                u = urllib.parse.urlparse(self.path)
                if u.path != "/ping":
                    record_activity()
                if not self._vpn_gate(u.path):
                    return
                q = urllib.parse.parse_qs(u.query)
                handler = {
                    "/devices": self._devices,
                    "/qualities": self._qualities,
                    "/quality": self._quality,
                    "/stop": self._stop,
                    "/play": self._play,
                    "/pause": self._pause,
                    "/seek": self._seek,
                    "/rewind": self._rewind,
                    "/status": self._status,
                    "/ping": self._ping,
                    "/settings": self._settings,
                    "/logs/tail": self._logs_tail,
                    "/logs/config": self._logs_config_get,
                    "/profiles": self._profiles,
                    "/strategies": self._strategies,
                    "/options": self._options,
                    "/saved": self._saved_get,
                    "/attempts": self._attempts,
                    "/lock": self._lock_get,
                    "/next": self._next,
                    "/prev": self._prev,
                    "/playlist/jump": self._playlist_jump,
                    "/playlists": self._playlists_get,
                    "/playlists/export": self._playlists_export,
                    "/queue": self._queue_get,
                    "/share": self._share_get,
                    "/media_server": self._share_get,
                    "/stream": self._stream,
                    "/preview": self._stream,
                    "/download": self._download,
                    "/screen/pull": self._screen_pull,
                    "/screen/chunks": self._screen_chunks,
                    "/screen/download": self._screen_download,
                    "/screen/status": self._screen_status,
                    "/cast/last": self._cast_last,
                    "/last_cast": self._cast_last,
                }.get(u.path)
                if handler:
                    handler(q)
                elif self._dispatch_preview_get(u.path):
                    return
                else:
                    self._json({"ok": False, "error": "not found"}, 404)
            except Exception as e:
                import traceback
                log(f"control: unhandled error in GET {self.path}: {e}\n{traceback.format_exc()}")
                try:
                    self._json({"ok": False, "error": str(e)}, 500)
                except Exception:
                    pass

        def do_POST(self):
            try:
                if not self._host_ok() or not self._authed():
                    return
                u = urllib.parse.urlparse(self.path)
                record_activity()
                try:
                    length = int(self.headers.get("Content-Length", 0) or 0)
                except ValueError:
                    length = 0
                if u.path == "/screen/chunk":
                    max_len = 16777216
                elif u.path in ("/playlists", "/playlists/import", "/playlists/update"):
                    max_len = 1048576
                else:
                    max_len = 262144
                if length > max_len:
                    self._json({"ok": False, "error": "request too large"}, 413)
                    return
                if u.path == "/screen/chunk":
                    raw_body = self.rfile.read(length) if length > 0 else b""
                    if not self._vpn_gate(u.path):
                        return
                    self._screen_chunk(urllib.parse.parse_qs(u.query), raw_body)
                    return
                body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
                if not self._vpn_gate(u.path):
                    return
                if u.path == "/screen/start":
                    self._screen_start(urllib.parse.parse_qs(u.query), body)
                    return
                if u.path == "/screen/stop":
                    self._screen_stop(urllib.parse.parse_qs(u.query), body)
                    return
                if u.path == "/preview/plan":
                    self._preview_plan(body)
                    return
                m_pclose = re.match(r"^/preview/([A-Za-z0-9_-]+)/close$", u.path)
                if m_pclose:
                    from ..preview import close_preview_session
                    self._json({"ok": True, "closed": close_preview_session(m_pclose.group(1))})
                    return
                q = urllib.parse.parse_qs(body)
                q_url = urllib.parse.parse_qs(u.query)
                for k, v in q_url.items():
                    if k not in q:
                        q[k] = v
                if u.path in ("/cast", "/append"):
                    is_append = (u.path == "/append") or ((q.get("append", ["0"])[0]).strip().lower() in ("1", "true", "yes"))
                    if is_append and state_mgr.is_alive():
                        self._append_to_cast(q)
                    else:
                        self._cast(q)
                elif u.path in ("/cast/retry", "/retry"):
                    self._retry_cast(q)
                elif u.path == "/tune":
                    self._tune(q, body)
                elif u.path == "/options":
                    # the picker's Tune: captured media and headers ride in the body, never the URL
                    self._options(q)
                elif u.path == "/saved":
                    self._saved_post(q, body)
                elif u.path == "/saved/delete":
                    self._saved_delete(q, body)
                elif u.path == "/lock":
                    self._lock_set(q, body)
                elif u.path == "/describe":
                    self._describe(q, body)
                elif u.path == "/site_allow":
                    self._site_allow_post(q, body)
                elif u.path == "/qualities":
                    self._qualities(q)
                elif u.path == "/recording":
                    self._recording(q)
                elif u.path == "/play":
                    self._play(q)
                elif u.path == "/pause":
                    self._pause(q)
                elif u.path == "/next":
                    self._next(q)
                elif u.path == "/prev":
                    self._prev(q)
                elif u.path == "/playlist/jump":
                    self._playlist_jump(q)
                elif u.path == "/playlists":
                    self._playlists_post(q, body)
                elif u.path in ("/playlists/update", "/playlists/rename"):
                    self._playlists_update(q, body)
                elif u.path == "/playlists/duplicate":
                    self._playlists_duplicate(q, body)
                elif u.path == "/playlists/delete":
                    self._playlists_delete(q, body)
                elif u.path == "/playlists/load":
                    self._playlists_load(q, body)
                elif u.path == "/playlists/import":
                    self._playlists_import(q, body)
                elif u.path == "/queue":
                    self._queue_post(q, body)
                elif u.path in ("/share/start", "/media_server/start"):
                    self._share_start(q)
                elif u.path in ("/share/stop", "/media_server/stop"):
                    self._share_stop(q)
                elif u.path in ("/share/refresh", "/media_server/refresh"):
                    self._share_refresh(q)
                elif u.path == "/seek":
                    self._seek(q)
                elif u.path == "/logs/config":
                    self._logs_config(body)
                elif u.path == "/settings":
                    self._settings(q)
                elif u.path == "/update":
                    self._update_now(q)
                elif u.path == "/quit":
                    self._quit(q)
                else:
                    self._json({"ok": False, "error": "not found"}, 404)
            except Exception as e:
                import traceback
                log(f"control: unhandled error in POST {self.path}: {e}\n{traceback.format_exc()}")
                try:
                    self._json({"ok": False, "error": str(e)}, 500)
                except Exception:
                    pass

        def do_DELETE(self):
            try:
                if not self._host_ok() or not self._authed():
                    return
                u = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(u.query)
                try:
                    length = int(self.headers.get("Content-Length", 0) or 0)
                except ValueError:
                    length = 0
                body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
                if u.path == "/saved":
                    self._saved_delete(q, body)
                elif u.path == "/playlists":
                    self._playlists_delete(q, body)
                elif u.path == "/lock":
                    from .device_lock import clear_lock
                    clear_lock()
                    self._json({"ok": True, "lock": None})
                elif u.path == "/site_allow":
                    self._site_allow_delete(q, body)
                else:
                    self._json({"ok": False, "error": "not found"}, 404)
            except Exception as e:
                import traceback
                log(f"control: unhandled error in DELETE {self.path}: {e}\n{traceback.format_exc()}")
                try:
                    self._json({"ok": False, "error": str(e)}, 500)
                except Exception:
                    pass

        def _devices(self, q):
            self._json({"ok": True, "devices": cached_devices()})

        def _qualities(self, q):
            qurl = (q.get("url", [""])[0]).strip()
            page_url = (q.get("page_url", [""])[0]).strip()
            raw_h = (q.get("h", [""])[0]).strip()
            raw_urls = (q.get("urls", [""])[0]).strip()
            raw_lad = (q.get("ladder", [""])[0]).strip()
            ldiag = (q.get("ldiag", [""])[0]).strip()
            ladder_dl = (q.get("ladder_download", [""])[0]).strip().lower() in ("1", "true", "yes")
            has_video = (q.get("has_video", [""])[0]).strip().lower() in ("1", "true", "yes")
            # the target device, when the popup names it: each quality then says if it can play there
            device = (q.get("device", [""])[0]).strip()
            caps = None
            if device:
                _dev = peek_device_by_host(device)
                caps = DeviceCaps(model=(_dev or {}).get("model", "") or (q.get("name", [""])[0]).strip() or device)
            res = resolve_qualities(
                qurl=qurl,
                raw_h=raw_h,
                raw_urls=raw_urls,
                raw_lad=raw_lad,
                ldiag=ldiag,
                caps=caps,
                page_url=page_url,
                validate=True,
                ladder_download=ladder_dl,
                has_video=has_video,
            )
            self._json(res)

        def _recording(self, q):
            urls_raw = (q.get("urls", [""])[0]).strip()
            page = (q.get("page", [""])[0]).strip()
            quality = q.get("quality", ["best"])[0]
            raw_h = (q.get("h", [""])[0]).strip()
            res = resolve_recording(urls_raw=urls_raw, page=page, quality=quality, raw_h=raw_h, rec_cache=state_mgr.rec_cache)
            self._json(res)

        def _describe(self, q, body):
            """One detected stream's length, for the extension's detected-videos list: the probe of the
            playlist the page already loaded (reused for 120 s, so this rarely asks the site again).
            Headers ride in the body (Referer/Origin/UA, never a Cookie in a URL)."""
            data = {k: v[0] for k, v in urllib.parse.parse_qs(body or "").items()}
            media = (data.get("url") or "").strip()
            if not media.startswith(("http://", "https://")):
                self._json({"ok": False, "error": "no media url"}, 400)
                return
            try:
                hmap = json.loads(data.get("h") or "{}")
                hmap = hmap if isinstance(hmap, dict) else {}
            except Exception:
                hmap = {}
            try:
                res = describe_stream(media, hmap)
                self._json(res)
            except Exception as e:
                log(f"control: describe failed ({type(e).__name__}: {str(e)[:80]})", logging.DEBUG)
                self._json({"ok": False, "error": type(e).__name__})

        def _lock_get(self, q):
            from .device_lock import get_lock
            self._json({"ok": True, "lock": get_lock()})

        def _lock_set(self, q, body):
            from .device_lock import set_lock
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    data = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
            host = (data.get("host") or data.get("device") or "").strip()
            if not host:
                self._json({"ok": False, "error": "no device to lock to"}, 400)
                return
            self._json({"ok": True, "lock": set_lock(host, data.get("name") or "")})

        def _cast_last(self, q):
            self._json({
                "ok": True,
                "last_cast": load_last_cast(),
                "failed_cast": load_failed_cast(),
            })

        def _retry_cast(self, q):
            failed = load_failed_cast() or load_last_cast()
            if not failed:
                self._json({"ok": False, "error": "no previous cast found to retry"}, 404)
                return
            target_desc = failed.get("name") or failed.get("device") or "default"
            log(f"control: [RETRY] re-triggering cast to {target_desc} ({failed.get('url') or failed.get('media')})")
            retry_q = {
                "url": [failed.get("url", "")],
                "device": [failed.get("device", "")],
                "name": [failed.get("name", "")],
                "title": [failed.get("title", "")],
                "quality": [failed.get("quality", "best")],
                "media": [failed.get("media", "")],
                "strategy": [failed.get("strategy", "")],
                "profile": [failed.get("profile", "")],
            }
            if failed.get("headers"):
                hdrs = failed["headers"]
                if isinstance(hdrs, dict):
                    retry_q["headers"] = [json.dumps(hdrs)]
                elif isinstance(hdrs, list):
                    retry_q["headers"] = [json.dumps(_headers_list_to_map(hdrs))]
            if failed.get("items"):
                retry_q["items"] = [json.dumps(failed["items"])]
            if failed.get("medias"):
                retry_q["medias"] = [failed["medias"] if isinstance(failed["medias"], str) else json.dumps(failed["medias"])]

            for k, v in q.items():
                if v and v[0]:
                    retry_q[k] = v

            self._cast(retry_q)

        def _cast(self, q):
            from .pipeline import CastPipeline, CastContext, PipelineError
            ctx = CastContext(
                request=q,
                state_mgr=state_mgr,
                lock_refusal=lambda dev: _refuse_locked(self, dev),
                self_script=self_script,
                handoff_fn=_handoff,
                last_src=last_src,
                finalize_attempt_fn=_finalize_and_record_previous_attempt,
            )
            try:
                CastPipeline.default().execute(ctx)
                if ctx.strategy != "screen-cast":
                    screen_hub.stop_all("superseded")
                self._json({
                    "ok": True,
                    "casting": True,
                    "kind": state_mgr.state.kind.value,
                    "strategy": ctx.strategy,
                    "title": ctx.title or ctx.url,
                    "duration": state_mgr.state.duration,
                    "queue_mode": state_mgr.state.queue_mode,
                    "current_track": state_mgr.state.current_track,
                    "current_track_title": state_mgr.state.current_track_title,
                    "playlist_count": state_mgr.state.playlist_count,
                    "playlist": state_mgr.state.playlist,
                })
            except PipelineError as e:
                if e.reason == "device-locked":
                    return
                save_failed_cast(ctx.cast_snap, reason=e.reason, error=e.message)
                log(f"control: [CAST FAILED] {e.reason}: {e.message}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.ERROR)
                self._json({"ok": False, "reason": e.reason, "error": e.message}, e.status_code)

        def _append_to_cast(self, q):
            url = (q.get("url", [""])[0]).strip()
            title = (q.get("title", [""])[0]).strip()
            media = (q.get("media", [""])[0]).strip()
            medias_raw = (q.get("medias", [""])[0]).strip()
            headers = parse_replay_headers(q.get("headers", [""])[0])
            hmap = _headers_list_to_map(headers)

            if media and not (media.startswith("http://") or media.startswith("https://")):
                media = ""

            # If media wasn't passed directly, resolve via ResolverRegistry
            if not media and url:
                try:
                    resolved = ResolverRegistry.resolve(url, hmap=hmap)
                    if resolved and resolved[0].url:
                        media = resolved[0].url
                except Exception:
                    pass

            target = media or url
            if not target:
                self._json({"ok": False, "error": "no media or url to append"}, 400)
                return

            dur = 0.0
            src = None
            try:
                from ..media.probe import probe
                src = probe([target], hmap, probe_media=True, guess=False)
                dur = float(getattr(getattr(src, "timeline", None), "duration", 0.0) or 0.0)
                if not title:
                    title = getattr(src, "title", "") or ""
            except Exception as e:
                log(f"control: probe for append failed: {e}", logging.DEBUG)

            if not title:
                title = fetch_stream_title(url) or url

            # Forward append request to running proxy worker if active
            rec = read_session() or {}
            local_url = rec.get("local_url", "")
            proxy_ok = False

            if local_url:
                try:
                    p_split = urllib.parse.urlsplit(local_url)
                    worker_port = p_split.port
                    worker_host = p_split.hostname or "127.0.0.1"
                    if worker_port:
                        worker_append_url = f"{p_split.scheme}://{worker_host}:{worker_port}/append"
                        payload = json.dumps({
                            "url": url,
                            "media_url": target,
                            "title": title,
                            "duration": dur,
                            "headers": hmap,
                        }).encode("utf-8")
                        req = urllib.request.Request(
                            worker_append_url,
                            data=payload,
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=5) as r:
                            resp_data = json.loads(r.read().decode("utf-8"))
                            if resp_data.get("ok"):
                                proxy_ok = True
                                if resp_data.get("duration"):
                                    dur = float(resp_data["duration"])
                except Exception as e:
                    log(f"control: worker /append HTTP failed ({e}); updating control state", logging.DEBUG)

            # Determine queue mode (append vs playlist)
            req_mode = (q.get("mode", [""])[0] or q.get("queue_mode", [""])[0]).strip().lower()
            if not req_mode:
                req_mode = "append" if (q.get("append_mode", ["0"])[0] in ("1", "true", "yes")) else (state_mgr.state.queue_mode or "append")
            strat_l = (state_mgr.state.strategy or "").lower()
            if state_mgr.state.kind.value == "cast" and strat_l not in ("proxied-hls", "stitched-mp4"):
                req_mode = "playlist"
            state_mgr.state.queue_mode = req_mode
            is_append_mode = (req_mode == "append")

            from ..core.playlist import PlaylistItem
            new_item = PlaylistItem(
                index=len(state_mgr.playlist.items),
                url=url,
                media_url=target,
                title=title,
                duration=dur,
                headers=hmap,
            )
            idx = state_mgr.append_item(new_item)
            write_session(playlist_count=state_mgr.state.playlist_count)
            try:
                pl_payload = [
                    {
                        "url": it.url,
                        "media": it.media_url,
                        "title": it.title,
                        "duration": it.duration,
                        "headers": it.headers,
                    }
                    for it in state_mgr.playlist.items
                ]
                with open(PLAYLIST_FILE, "w", encoding="utf-8") as pf:
                    json.dump({"items": pl_payload, "mode": state_mgr.state.queue_mode}, pf)
            except Exception as e_pl:
                log(f"control: error updating PLAYLIST_FILE on append: {e_pl}", logging.WARNING)

            player = state_mgr.get_player()
            if isinstance(player, NullPlayer) and state_mgr.state.device:
                dev = state_mgr.state.device
                kind = state_mgr.state.kind.value
                ctrl = ""
                if kind != "cast":
                    dev_peek = peek_device_by_host(dev)
                    ctrl = dev_peek.get("control_url", "") if dev_peek else ""
                    if not ctrl:
                        ctrl = _dlna_control_for(dev, "")
                player = create_player(kind=kind, target=dev, control_url=ctrl)
                state_mgr.set_player(player)

            if not is_append_mode and idx == state_mgr.state.current_track + 1 and player:
                try:
                    nxt_u, nxt_t, nxt_meta = state_mgr._get_track_target(idx)
                    player.set_next(nxt_u, nxt_t, meta=nxt_meta)
                    log(f"control: staged track #{idx} '{new_item.title}' via SetNextAVTransportURI on {state_mgr.state.device}")
                except Exception as e_next:
                    log(f"control: set_next for track #{idx} error: {e_next}")

            log(f"control: appended video #{idx} '{title}' ({dur:.0f}s) to cast -> total {state_mgr.state.duration:.0f}s ({state_mgr.state.playlist_count} videos, mode={req_mode})")
            self._json({
                "ok": True,
                "appended": True,
                "index": idx,
                "queue_mode": state_mgr.state.queue_mode,
                "current_track": state_mgr.state.current_track,
                "current_track_title": state_mgr.state.current_track_title,
                "duration": dur,
                "total_duration": state_mgr.state.duration,
                "playlist_count": state_mgr.state.playlist_count,
                "playlist": state_mgr.state.playlist,
                "title": title,
            })

        def _quality(self, q):
            _safe_unlink(PROXY_LINK_FILE)
            val = _safe_quality(q.get("value", [""])[0])
            alive, snap = state_mgr.get_snap()
            if not state_mgr.state.url:
                self._json({"ok": True, "quality": val, "casting": False})
                return
            state_mgr.state.hold = True
            state_mgr.state.auto_note = {}
            if val == state_mgr.state.quality:
                self._json({"ok": True, "quality": val, "casting": True, "unchanged": True})
                return

            state_mgr.state.quality = val
            state_mgr.set_grace(10.0)
            epoch = state_mgr.bump_epoch()
            relaunch_current(
                state_mgr.state.url,
                state_mgr.state.device,
                val,
                state_mgr.state.media_url,
                [f"{k}={v}" for k, v in state_mgr.state.headers.items()],
                state_mgr.state.kind.value,
                {
                    "uuid": state_mgr.state.cast_uuid,
                    "port": state_mgr.state.cast_port,
                    "model": state_mgr.state.cast_model,
                    "name": state_mgr.state.cast_name,
                },
                state_mgr.state.title,
                hold=True,
            )
            self._json({"ok": True, "quality": val, "casting": True})

        def _parse_json_or_qs(self, q, raw_body: str = "") -> Dict[str, Any]:
            data: Dict[str, Any] = {}
            if raw_body and raw_body.strip():
                try:
                    parsed = json.loads(raw_body)
                    if isinstance(parsed, dict):
                        data.update(parsed)
                except Exception:
                    pass
            for k, v in q.items():
                if k not in data and v:
                    data[k] = v[0]
            return data

        def _screen_start(self, q, raw_body: str = ""):
            data = self._parse_json_or_qs(q, raw_body)
            title = str(data.get("title") or "Tab / Screen Cast")
            try:
                width = int(data.get("width") or data.get("w") or 0)
            except (TypeError, ValueError):
                width = 0
            try:
                height = int(data.get("height") or data.get("h") or 0)
            except (TypeError, ValueError):
                height = 0
            try:
                fps = int(data.get("fps") or 30)
            except (TypeError, ValueError):
                fps = 30
            mime_type = str(data.get("mimeType") or data.get("mime_type") or "video/webm")

            sess = screen_hub.create(
                title=title,
                width=width,
                height=height,
                fps=fps,
                mime_type=mime_type,
            )
            actual_port = getattr(getattr(self, "server", None), "server_port", port) or port
            pull_qs = urllib.parse.urlencode({
                "sid": sess.sid,
                "token": TOKEN,
                "w": sess.width,
                "h": sess.height,
                "fps": sess.fps,
            })
            pull_url = f"http://127.0.0.1:{actual_port}/screen/pull?{pull_qs}"
            log(f"control: screen session {sess.sid} started ({sess.width}x{sess.height}@{sess.fps}, {sess.mime_type})")
            self._json({
                "ok": True,
                "sid": sess.sid,
                "pull_url": pull_url,
                "status": sess.status(),
            })

        def _screen_chunk(self, q, raw_body: bytes):
            sid = (q.get("sid", [""])[0]).strip()
            if not sid:
                self._json({"ok": False, "error": "missing sid"}, 400)
                return
            sess = screen_hub.get(sid)
            if sess is None:
                self._json({"ok": False, "error": "unknown screen session"}, 404)
                return
            if sess.closed:
                self._json({"ok": False, "error": "screen session closed", "closed": True}, 409)
                return
            ok = sess.push(raw_body)
            self._json({"ok": ok, "sid": sid, "bytes_received": sess.bytes_received})

        def _screen_stop(self, q, raw_body: str = ""):
            data = self._parse_json_or_qs(q, raw_body)
            sid = str(data.get("sid") or "").strip()
            reason = str(data.get("reason") or "stopped")
            if sid:
                stopped = 1 if screen_hub.stop(sid, reason=reason) else 0
            else:
                stopped = screen_hub.stop_all(reason=reason)
            self._json({"ok": True, "stopped": stopped})

        def _screen_status(self, q):
            sid = (q.get("sid", [""])[0]).strip()
            if sid:
                sess = screen_hub.get(sid)
                if sess is None:
                    self._json({"ok": False, "error": "unknown screen session"}, 404)
                    return
                self._json({"ok": True, "session": sess.status()})
                return
            self._json({"ok": True, "sessions": screen_hub.list_status()})

        def _screen_download(self, q):
            raw_sids = (q.get("sids", [""])[0] or q.get("sid", [""])[0] or "").strip()
            sids = [s.strip() for s in raw_sids.split(",") if s.strip() and s.strip().isalnum()]
            title = (q.get("title", ["screen-recording"])[0] or "screen-recording").strip()
            safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", title).strip(" .") or "screen-recording"
            rec_dir = os.path.join(os.path.expanduser("~"), ".local", "share", "streaming-lan-cast", "recordings")
            paths: List[str] = []
            mime = "video/webm"
            for sid in sids:
                sess = screen_hub.get(sid)
                p = sess.recording_path if sess else ""
                if sess and sess.mime_type:
                    mime = sess.mime_type
                if not p or not os.path.isfile(p):
                    for ext, m in ((".webm", "video/webm"), (".mp4", "video/mp4")):
                        cand = os.path.join(rec_dir, f"slc_rec_{sid}{ext}")
                        if os.path.isfile(cand):
                            p, mime = cand, m
                            break
                if p and os.path.isfile(p):
                    paths.append(p)
            if not paths:
                self._json({"ok": False, "error": "no recorded file found"}, 404)
                return
            ext = ".mp4" if "mp4" in mime.lower() else ".webm"
            fname = f"{safe_name[:80]}{ext}"
            if len(paths) == 1:
                size = os.path.getsize(paths[0])
                self.send_response(200)
                self.send_header("Content-Type", mime.split(";")[0] or "video/webm")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    with open(paths[0], "rb") as fp:
                        while True:
                            buf = fp.read(262144)
                            if not buf:
                                break
                            self.wfile.write(buf)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            ff = _ffmpeg_bin()
            if not ff:
                self._json({"ok": False, "error": "ffmpeg not found for multi-part download"}, 500)
                return
            import tempfile
            list_fd, list_path = tempfile.mkstemp(prefix="slc_concat_", suffix=".txt")
            try:
                with os.fdopen(list_fd, "w", encoding="utf-8") as lf:
                    for p in paths:
                        esc = p.replace("'", "'\\''")
                        lf.write(f"file '{esc}'\n")
                out_fmt = "mp4" if ext == ".mp4" else "webm"
                cmd = [ff, "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", list_path, "-c", "copy"]
                if out_fmt == "mp4":
                    cmd.extend(["-movflags", "frag_keyframe+empty_moov+default_base_moof"])
                cmd.extend(["-f", out_fmt, "pipe:1"])
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4" if out_fmt == "mp4" else "video/webm")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    while True:
                        buf = proc.stdout.read(262144)
                        if not buf:
                            break
                        self.wfile.write(buf)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try: proc.terminate(); proc.wait(timeout=2)
                    except Exception: pass
            finally:
                try: os.unlink(list_path)
                except OSError: pass

        def _download(self, q):
            raw_url = normalize_media_url((q.get("url", [""])[0] or "").strip())
            if not raw_url or not raw_url.startswith(("http://", "https://")):
                self._send_stream_error(400, "Missing or invalid url", reason="invalid_url")
                return
            page_url = normalize_media_url((q.get("page_url", [""])[0] or "").strip())
            req_quality = (q.get("quality", ["best"])[0] or "best").strip()
            title = (q.get("title", ["video"])[0] or "video").strip()
            safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", title).strip(" .") or "video"
            hdrs: Dict[str, str] = {}
            raw_h = (q.get("headers", [""])[0] or "").strip()
            if raw_h:
                try:
                    parsed = json.loads(raw_h)
                    if isinstance(parsed, dict):
                        hdrs = {str(k): str(v) for k, v in parsed.items() if k and v}
                except Exception:
                    pass

            from ..preview.planner import PreviewPlanError, plan_preview
            try:
                sess = plan_preview(
                    source_url=raw_url,
                    page_url=page_url,
                    headers=hdrs,
                    quality=req_quality,
                    title=title,
                )
            except PreviewPlanError as exc:
                self._send_stream_error(exc.code, exc.message, reason=exc.reason)
                return

            if sess.kind == "live":
                self._send_stream_error(400, "Cannot download an unbounded live stream", reason="live")
                return

            tracks = getattr(sess, "tracks", None) or []
            if not tracks:
                self._send_stream_error(404, "No downloadable media track found", reason="no_track")
                return

            if sess.kind == "direct" and len(tracks) == 1 and getattr(tracks[0], "url", ""):
                t0 = tracks[0]
                ext = ".webm" if ".webm" in t0.url.lower() else ".mp4"
                fname = f"{safe_name[:80]}{ext}"
                client = FetchClient(headers=getattr(t0, "headers", None) or hdrs, impersonate=True)
                try:
                    resp = client.get(t0.url, stream=True, timeout=30.0)
                except Exception as exc:
                    self._send_stream_error(502, f"Download fetch failed: {exc}", reason="fetch_failed")
                    return
                self.send_response(200)
                self.send_header("Content-Type", resp.headers.get("Content-Type") or ("video/webm" if ext == ".webm" else "video/mp4"))
                if resp.headers.get("Content-Length"):
                    self.send_header("Content-Length", resp.headers["Content-Length"])
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    for chunk in resp.iter_content(chunk_size=262144):
                        if chunk:
                            self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            ff = _ffmpeg_bin()
            if not ff:
                self._send_stream_error(500, "ffmpeg not found", reason="no_ffmpeg")
                return

            cmd = [ff, "-hide_banner", "-loglevel", "error"]
            bridge_stops = []
            try:
                for tr in tracks[:2]:
                    t_url = getattr(tr, "url", "")
                    t_hdrs = getattr(tr, "headers", None) or hdrs
                    if not t_url:
                        continue
                    if "googlevideo.com" in t_url.lower():
                        b_url, b_stop = start_fetch_bridge(t_url, t_hdrs)
                        bridge_stops.append(b_stop)
                        cmd.extend(["-i", b_url])
                    else:
                        if t_hdrs:
                            h_lines = "".join(f"{k}: {v}\r\n" for k, v in t_hdrs.items())
                            cmd.extend(["-headers", h_lines])
                        cmd.extend(["-i", t_url])
                cmd.extend(["-c", "copy", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"])
                fname = f"{safe_name[:80]}.mp4"
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    while True:
                        buf = proc.stdout.read(262144)
                        if not buf:
                            break
                        self.wfile.write(buf)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try: proc.terminate(); proc.wait(timeout=2)
                    except Exception: pass
            finally:
                for stp in bridge_stops:
                    try: stp()
                    except Exception: pass

        def _screen_chunks(self, q):
            sid = (q.get("sid", [""])[0]).strip()
            try:
                since = int((q.get("since", ["0"])[0]).strip() or "0")
            except ValueError:
                since = 0
            sess = screen_hub.get(sid) if sid else None
            if sess is None:
                # Fallback: serve persisted disk recording from prior session / daemon restart
                rec_dir = os.path.join(os.path.expanduser("~"), ".local", "share", "streaming-lan-cast", "recordings")
                disk_path = ""
                disk_mime = "video/webm"
                if sid and sid.isalnum():
                    for ext, m in ((".webm", "video/webm"), (".mp4", "video/mp4")):
                        cand = os.path.join(rec_dir, f"slc_rec_{sid}{ext}")
                        if os.path.isfile(cand):
                            disk_path, disk_mime = cand, m
                            break
                if not disk_path:
                    self._json({"ok": False, "error": "unknown screen session"}, 404)
                    return
                data = b""
                if since == 0:
                    try:
                        with open(disk_path, "rb") as fp:
                            data = fp.read()
                    except OSError:
                        data = b""
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Slc-Next-Seq", "1")
                self.send_header("X-Slc-Closed", "1")
                self.send_header("X-Slc-Mime", disk_mime)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Expose-Headers", "X-Slc-Next-Seq, X-Slc-Closed, X-Slc-Mime")
                self.end_headers()
                if data:
                    try:
                        self.wfile.write(data)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                return
            next_seq, data, is_closed = sess.read_chunks_since(since)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Slc-Next-Seq", str(next_seq))
            self.send_header("X-Slc-Closed", "1" if is_closed else "0")
            self.send_header("X-Slc-Mime", sess.mime_type or "video/webm")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "X-Slc-Next-Seq, X-Slc-Closed, X-Slc-Mime")
            self.end_headers()
            if data:
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        def _screen_pull(self, q):
            sid = (q.get("sid", [""])[0]).strip()
            sess = screen_hub.get(sid) if sid else None
            if sess is None:
                self._json({"ok": False, "error": "unknown screen session"}, 404)
                return
            from_start = (q.get("from", [""])[0]).strip() == "0"
            rec_path = sess.recording_path
            if sess.closed and rec_path and os.path.isfile(rec_path):
                size = os.path.getsize(rec_path)
                rng_hdr = (self.headers.get("Range") or "").strip()
                start, end = 0, max(0, size - 1)
                status = 200
                if rng_hdr.startswith("bytes=") and size > 0:
                    spec = rng_hdr[6:].split(",")[0].strip()
                    p0, _, p1 = spec.partition("-")
                    try:
                        if p0:
                            start = max(0, int(p0))
                            end = int(p1) if p1 else (size - 1)
                        elif p1:
                            start = max(0, size - int(p1))
                        end = min(end, size - 1)
                        if start <= end < size:
                            status = 206
                        else:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.end_headers()
                            return
                    except ValueError:
                        start, end, status = 0, size - 1, 200
                length = (end - start + 1) if size > 0 else 0
                self.send_response(status)
                self.send_header("Content-Type", sess.mime_type or "video/webm")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    with open(rec_path, "rb") as fp:
                        fp.seek(start)
                        rem = length
                        while rem > 0:
                            buf = fp.read(min(262144, rem))
                            if not buf:
                                break
                            self.wfile.write(buf)
                            rem -= len(buf)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            self.send_response(200)
            self.send_header("Content-Type", sess.mime_type or "video/webm")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                it = sess.iter_from_start() if from_start else sess.wait_and_iter()
                for chunk in it:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _stop(self, q):
            _safe_unlink(PROXY_ERR_FILE)
            _safe_unlink(PROXY_LINK_FILE)
            from ..config import PLAYLIST_FILE
            _safe_unlink(PLAYLIST_FILE)
            _finalize_and_record_previous_attempt(state_mgr.state.url, state_mgr.state.device, wait_s=3.0)
            screen_hub.stop_all("stop")
            clear_session()
            pid = _read_pidfile()
            dev = state_mgr.state.device
            kind = state_mgr.state.kind.value
            cinfo = {
                "uuid": state_mgr.state.cast_uuid,
                "port": state_mgr.state.cast_port,
                "model": state_mgr.state.cast_model,
                "name": state_mgr.state.cast_name,
            }
            player = state_mgr.get_player()
            if isinstance(player, NullPlayer) and dev:
                ctrl = ""
                if kind != "cast":
                    dev_peek = peek_device_by_host(dev)
                    ctrl = dev_peek.get("control_url", "") if dev_peek else ""
                    if not ctrl:
                        ctrl = _dlna_control_for(dev, "")
                player = create_player(
                    kind=kind,
                    target=dev,
                    control_url=ctrl,
                    port=cinfo.get("port", 8009),
                    uuid=cinfo.get("uuid", ""),
                    model=cinfo.get("model", ""),
                    name=cinfo.get("name", ""),
                )
            state_mgr.reset()
            state_mgr.start_stopping(6.0)

            def _async_stop(target_player, target_pid: Optional[int], target_dev: str):
                try:
                    res = target_player.stop()
                    log(f"control: stop sent to {target_dev or 'player'} (ok={res.ok})")
                except Exception as e:
                    log(f"control: error sending stop to player: {e}")
                # Allow receiver (4XVR/TV) 400ms grace period to receive Stop and cleanly close socket
                time.sleep(0.4)
                if target_pid and _pid_is_proxy(target_pid):
                    PLATFORM.terminate_process_tree(target_pid)
                if _read_pidfile() == target_pid:
                    _safe_unlink(PIDFILE)

            threading.Thread(
                target=_async_stop,
                args=(player, pid, dev),
                daemon=True,
                name="slc-stop-worker",
            ).start()
            self._json({"ok": True})

        def _play(self, q):
            player = state_mgr.get_player()
            res = player.play()
            if not res.ok:
                state_mgr.set_last_error(res)
            self._json(res.to_dict())

        def _pause(self, q):
            player = state_mgr.get_player()
            res = player.pause()
            if not res.ok:
                state_mgr.set_last_error(res)
            self._json(res.to_dict())

        def _track_nav_resp(self, res):
            d = {
                "ok": res.ok,
                "current_track": state_mgr.state.current_track,
                "title": state_mgr.state.current_track_title,
                "playlist_count": state_mgr.state.playlist_count,
                "queue_mode": state_mgr.state.queue_mode,
                "playlist": state_mgr.state.playlist,
            }
            if res.reason:
                d["reason"] = res.reason
            if res.error_detail:
                d["error"] = res.error_detail
            self._json(d)

        def _next(self, q):
            res = state_mgr.next_track(relaunch_fn=_relaunch_playlist_track)
            if not res.ok:
                state_mgr.set_last_error(res)
            self._track_nav_resp(res)

        def _prev(self, q):
            res = state_mgr.prev_track(relaunch_fn=_relaunch_playlist_track)
            if not res.ok:
                state_mgr.set_last_error(res)
            self._track_nav_resp(res)

        def _playlist_jump(self, q):
            idx_str = (q.get("index", ["0"])[0]).strip()
            try:
                target_idx = int(idx_str)
            except ValueError:
                target_idx = 0
            if target_idx < 0 or target_idx >= len(state_mgr.playlist.items):
                self._json({"ok": False, "error": "Index out of range"}, 400)
                return
            res = state_mgr.jump_track(target_idx, relaunch_fn=_relaunch_playlist_track)
            if not res.ok:
                state_mgr.set_last_error(res)
            self._track_nav_resp(res)

        def _queue_get(self, q=None):
            from ..servers.media_server import get_queue_items
            from ..servers.queue_quality import quality_of
            items = [dict(it, res=quality_of(it) or it.get("res") or "") for it in get_queue_items()]
            self._json({"ok": True, "items": items, "count": len(items)})

        def _queue_post(self, q, body):
            from ..servers.media_server import save_queue_items
            mode = (q.get("mode", [""])[0] or q.get("queue_mode", [""])[0]).strip().lower()
            if not mode:
                mode = "append" if (q.get("append_mode", ["0"])[0] in ("1", "true", "yes")) else ""
            raw_items = q.get("items", [""])[0]
            items = []
            if raw_items:
                try:
                    items = json.loads(raw_items)
                except Exception:
                    pass
            elif body:
                try:
                    data = json.loads(body)
                    items = data if isinstance(data, list) else data.get("items", [])
                    if isinstance(data, dict) and not mode:
                        mode = data.get("mode", "") or data.get("queue_mode", "")
                except Exception:
                    pass
            if isinstance(items, list):
                save_queue_items(items, mode=mode)
                from ..servers.queue_quality import quality_of
                for it in items:
                    if isinstance(it, dict):
                        quality_of(it)          # start looking now, so the lists have it soon
            self._json({"ok": True, "count": len(items) if isinstance(items, list) else 0, "mode": mode or "playlist"})

        def _parse_body_dict(self, q, body):
            data = {}
            if body:
                stripped = body.lstrip("\ufeff").strip()
                if stripped.startswith("{"):
                    try:
                        parsed = json.loads(stripped)
                        if isinstance(parsed, dict):
                            data = parsed
                    except Exception:
                        data = {}
                if not data:
                    parsed_qs = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in parsed_qs.items()}
            if q:
                for k, v in q.items():
                    if k not in data:
                        data[k] = v[0] if isinstance(v, list) and len(v) == 1 else v
            return data

        def _playlists_get(self, q=None):
            from ..core.playlists import get_playlist, list_playlists
            pid = ((q or {}).get("id", [""])[0] or "").strip()
            if pid:
                pl = get_playlist(pid)
                if not pl:
                    self._json({"ok": False, "error": "playlist not found"}, 404)
                    return
                self._json({"ok": True, "playlist": pl})
                return
            playlists = list_playlists()
            self._json({"ok": True, "playlists": playlists, "count": len(playlists)})

        def _playlists_post(self, q, body):
            from ..core.playlists import create_playlist, list_playlists
            from ..servers.media_server import get_queue_items
            data = self._parse_body_dict(q, body)
            name = data.get("name", "")
            mode = data.get("mode") or data.get("queue_mode") or "append"
            pid = data.get("id") or None
            overwrite = str(data.get("overwrite", "")).strip().lower() in ("1", "true", "yes")
            from_queue = str(data.get("from_queue", "")).strip().lower() in ("1", "true", "yes")

            items = data.get("items")
            if items is None and from_queue:
                items = get_queue_items()
            elif items is None:
                items = []

            try:
                pl = create_playlist(
                    name=name,
                    items=items,
                    mode=mode,
                    playlist_id=pid,
                    overwrite=overwrite,
                )
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            self._json({"ok": True, "playlist": pl, "playlists": list_playlists()})

        def _playlists_update(self, q, body):
            from ..core.playlists import (
                add_playlist_items,
                list_playlists,
                remove_playlist_item,
                reorder_playlist_items,
                update_playlist,
            )
            data = self._parse_body_dict(q, body)
            pid = (data.get("id") or "").strip()
            if not pid:
                self._json({"ok": False, "error": "playlist id is required"}, 400)
                return
            try:
                pl = None
                if "add_items" in data and data["add_items"] is not None:
                    pl = add_playlist_items(pid, data["add_items"])
                if "remove_index" in data and data["remove_index"] is not None:
                    pl = remove_playlist_item(pid, int(data["remove_index"]))
                if "order" in data and data["order"] is not None:
                    raw_order = data["order"]
                    if isinstance(raw_order, str):
                        raw_order = json.loads(raw_order)
                    pl = reorder_playlist_items(pid, [int(i) for i in raw_order])
                if any(k in data and data[k] is not None for k in ("name", "items", "mode", "queue_mode")):
                    pl = update_playlist(
                        pid,
                        name=data.get("name"),
                        items=data.get("items"),
                        mode=data.get("mode") if data.get("mode") is not None else data.get("queue_mode"),
                    )
                if pl is None:
                    self._json({"ok": False, "error": "no update fields provided"}, 400)
                    return
            except KeyError as exc:
                self._json({"ok": False, "error": str(exc)}, 404)
                return
            except (ValueError, IndexError, TypeError) as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            self._json({"ok": True, "playlist": pl, "playlists": list_playlists()})

        def _playlists_duplicate(self, q, body):
            from ..core.playlists import duplicate_playlist, list_playlists
            data = self._parse_body_dict(q, body)
            pid = (data.get("id") or "").strip()
            if not pid:
                self._json({"ok": False, "error": "playlist id is required"}, 400)
                return
            try:
                pl = duplicate_playlist(pid, new_name=data.get("name"))
            except KeyError as exc:
                self._json({"ok": False, "error": str(exc)}, 404)
                return
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            self._json({"ok": True, "playlist": pl, "playlists": list_playlists()})

        def _playlists_delete(self, q, body):
            from ..core.playlists import delete_playlist, list_playlists
            data = self._parse_body_dict(q, body)
            pid = (data.get("id") or "").strip()
            if not pid:
                self._json({"ok": False, "error": "playlist id is required"}, 400)
                return
            deleted = delete_playlist(pid)
            if not deleted:
                self._json({"ok": False, "error": "playlist not found", "deleted": False}, 404)
                return
            self._json({"ok": True, "deleted": True, "id": pid, "playlists": list_playlists()})

        def _playlists_load(self, q, body):
            from ..core.playlists import get_playlist
            from ..servers.media_server import save_queue_items
            data = self._parse_body_dict(q, body)
            pid = (data.get("id") or "").strip()
            if not pid:
                self._json({"ok": False, "error": "playlist id is required"}, 400)
                return
            pl = get_playlist(pid)
            if not pl:
                self._json({"ok": False, "error": "playlist not found"}, 404)
                return
            save_queue_items(pl["items"], mode=pl["mode"])
            self._json({
                "ok": True,
                "playlist": pl,
                "items": pl["items"],
                "mode": pl["mode"],
                "count": len(pl["items"]),
            })

        def _playlists_export(self, q=None):
            from ..core.playlists import export_playlist_json, export_playlist_m3u, get_playlist
            pid = ((q or {}).get("id", [""])[0] or "").strip() or None
            fmt = ((q or {}).get("format", ["json"])[0] or "json").strip().lower()
            if fmt == "m3u8":
                fmt = "m3u"
            if fmt not in ("json", "m3u"):
                self._json({"ok": False, "error": f"unsupported export format: {fmt}"}, 400)
                return
            fname_base = "playlists"
            if pid:
                pl = get_playlist(pid)
                if not pl:
                    self._json({"ok": False, "error": "playlist not found"}, 404)
                    return
                fname_base = pl["id"]
            if fmt == "m3u":
                try:
                    m3u_text = export_playlist_m3u(pid)
                except KeyError as exc:
                    self._json({"ok": False, "error": str(exc)}, 404)
                    return
                body_bytes = m3u_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname_base}.m3u8"')
                ao = self._allow_origin()
                if ao:
                    self.send_header("Access-Control-Allow-Origin", ao)
                    self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
                    self.send_header("Vary", "Origin")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(body_bytes)
                except OSError:
                    pass
                return
            try:
                bundle = export_playlist_json(pid)
            except KeyError as exc:
                self._json({"ok": False, "error": str(exc)}, 404)
                return
            self._json({"ok": True, **bundle})

        def _playlists_import(self, q, body):
            from ..core.playlists import import_playlists, list_playlists
            fmt = ((q or {}).get("format", [""])[0] or "").strip() or "auto"
            name = ((q or {}).get("name", [""])[0] or "").strip() or "Imported Playlist"
            mode = ((q or {}).get("mode", [""])[0] or "").strip()
            collision = ((q or {}).get("collision", [""])[0] or "").strip() or "rename"
            payload: Any = body

            stripped = (body or "").lstrip("\ufeff").strip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict) and "data" in parsed and "playlists" not in parsed and "items" not in parsed:
                        payload = parsed.get("data")
                        fmt = parsed.get("format") or fmt
                        name = parsed.get("name") or name
                        mode = parsed.get("mode") or mode
                        collision = parsed.get("collision") or collision
                    else:
                        payload = parsed
                except json.JSONDecodeError:
                    payload = body
            elif body and not stripped.upper().startswith("#EXT"):
                # Try form-encoded body (data=...&format=...&name=...)
                parsed_qs = urllib.parse.parse_qs(body)
                if "data" in parsed_qs:
                    payload = parsed_qs["data"][0]
                    fmt = parsed_qs.get("format", [fmt])[0] or fmt
                    name = parsed_qs.get("name", [name])[0] or name
                    mode = parsed_qs.get("mode", [mode])[0] or mode
                    collision = parsed_qs.get("collision", [collision])[0] or collision

            try:
                res = import_playlists(
                    payload,
                    fmt=fmt,
                    default_name=name,
                    mode=mode,
                    collision=collision,
                )
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            self._json({
                "ok": True,
                "imported": res["imported"],
                "skipped": res["skipped"],
                "count": res["count"],
                "playlists": list_playlists(),
            })

        def _share_get(self, q=None):
            from ..servers.media_server import get_media_server_info
            self._json(get_media_server_info())

        def _share_start(self, q=None):
            from ..servers.media_server import start_media_server, get_media_server_info
            start_media_server()
            self._json(get_media_server_info())

        def _share_stop(self, q=None):
            from ..servers.media_server import stop_media_server, get_media_server_info
            stop_media_server()
            self._json(get_media_server_info())

        def _share_refresh(self, q=None):
            from ..servers.media_server import refresh_media_server
            self._json(refresh_media_server())

        def _send_stream_cors(self):
            ao = self._allow_origin()
            self.send_header("Access-Control-Allow-Origin", ao or "*")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Range, X-LanCast-Token, Content-Type")
            self.send_header(
                "Access-Control-Expose-Headers",
                "Content-Length, Content-Range, Accept-Ranges, Content-Type, X-Slc-Error, X-Slc-Reason, X-Slc-Duration, X-Slc-Live, X-Slc-Yt-State",
            )
            if ao:
                self.send_header("Vary", "Origin")

        def _send_stream_error(self, code: int, msg: str, reason: str = ""):
            clean_msg = re.sub(r"[\r\n\x00]+", " ", str(msg or "")).strip()[:240]
            payload = json.dumps({"ok": False, "code": code, "reason": reason, "error": clean_msg}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if clean_msg:
                self.send_header("X-Slc-Error", clean_msg)
            if reason:
                self.send_header("X-Slc-Reason", re.sub(r"[\r\n\x00]+", "", str(reason))[:64])
            self._send_stream_cors()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _preview_plan(self, body: str):
            from ..preview import PreviewPlanError, create_preview_plan
            try:
                payload = json.loads(body) if body else {}
            except Exception:
                self._send_stream_error(400, "Invalid JSON payload", reason="invalid_json")
                return
            if not isinstance(payload, dict):
                self._send_stream_error(400, "Expected JSON object", reason="invalid_payload")
                return
            url = str(payload.get("url") or "").strip()
            page_url = str(payload.get("page_url") or "").strip()
            quality = _safe_quality(str(payload.get("quality") or "").strip())
            title = str(payload.get("title") or "").strip()
            headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
            candidates = payload.get("candidates") if isinstance(payload.get("candidates"), list) else []
            supported_codecs = payload.get("supported_codecs") if isinstance(payload.get("supported_codecs"), list) else None
            tok = (self.headers.get("X-LanCast-Token") or "").strip() or TOKEN
            try:
                sess = create_preview_plan(
                    url=url,
                    page_url=page_url,
                    quality=quality,
                    headers=headers,
                    candidates=candidates,
                    supported_codecs=supported_codecs,
                    title=title,
                )
            except PreviewPlanError as exc:
                self._send_stream_error(exc.code, exc.message, reason=exc.reason)
                return
            self._json(sess.to_plan_dict(token=tok))

        def _dispatch_preview_get(self, path: str) -> bool:
            from ..preview import serve_preview_init, serve_preview_live, serve_preview_media, serve_preview_segment
            m_media = re.match(r"^/preview/([A-Za-z0-9_-]+)/media$", path)
            if m_media:
                serve_preview_media(self, m_media.group(1))
                return True
            m_live = re.match(r"^/preview/([A-Za-z0-9_-]+)/live$", path)
            if m_live:
                serve_preview_live(self, m_live.group(1))
                return True
            m_init = re.match(r"^/preview/([A-Za-z0-9_-]+)/init/([A-Za-z0-9_-]+)(?:/([A-Za-z0-9_-]+))?$", path)
            if m_init:
                serve_preview_init(self, m_init.group(1), m_init.group(2), m_init.group(3) or "0")
                return True
            m_seg = re.match(r"^/preview/([A-Za-z0-9_-]+)/seg/([A-Za-z0-9_-]+)/(\d+)$", path)
            if m_seg:
                serve_preview_segment(self, m_seg.group(1), m_seg.group(2), int(m_seg.group(3)))
                return True
            return False

        def _serve_mp4_bytes(self, data: bytes, dummy_hdr: bool = False):
            from ..servers.mp4_hls_slicer import format_range_response
            st, hdrs, body = format_range_response(data, self.headers.get("Range"))
            self.send_response(st)
            for hk, hv in hdrs:
                if hk.lower() == "content-type":
                    self.send_header("Content-Type", "video/mp4")
                else:
                    self.send_header(hk, hv)
            if dummy_hdr:
                self.send_header("X-Slc-Dummy", "1")
            self._send_stream_cors()
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)

        def _stream(self, q):
            if (q.get("dummy", [""])[0] or "").strip().lower() in ("1", "true", "yes"):
                from ..servers.mp4_hls_slicer import generate_white_mp4_bytes
                try:
                    d_sec = float(q.get("dur", ["5"])[0] or 5.0)
                except ValueError:
                    d_sec = 5.0
                data = generate_white_mp4_bytes(d_sec)
                if data:
                    self._serve_mp4_bytes(data, dummy_hdr=True)
                    return

            def _is_http_url(u: str) -> bool:
                try:
                    parts = urllib.parse.urlsplit(u)
                    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)
                except Exception:
                    return False

            raw_url = normalize_media_url((q.get("url", [""])[0] or "").strip())
            if not raw_url or not _is_http_url(raw_url):
                log(f"stream: rejected invalid url={raw_url[:80]!r}", logging.WARNING)
                self._send_stream_error(400, "Missing or invalid http(s) url parameter", reason="invalid_url")
                return

            page_url = normalize_media_url((q.get("page_url", [""])[0] or "").strip())
            fallback_dummy = (q.get("fallback_dummy", [""])[0] or "").strip().lower() in ("1", "true", "yes")

            headers_raw = q.get("headers", [""])[0]
            headers = {}
            if headers_raw:
                try:
                    parsed_h = json.loads(headers_raw)
                    if isinstance(parsed_h, dict):
                        headers = {str(k): str(v) for k, v in parsed_h.items() if k and v is not None}
                except Exception:
                    pass
            if not headers:
                from ..servers.media_server import get_queue_items
                for it in get_queue_items():
                    if it.get("media") == raw_url or it.get("url") == raw_url:
                        headers = dict(it.get("headers") or {})
                        break
            if not headers:
                last_c = load_last_cast() or {}
                if last_c.get("media") == raw_url:
                    for h in (last_c.get("headers") or []):
                        if "=" in h:
                            k, v = h.split("=", 1)
                            headers[k.strip()] = v.strip()

            if not any(k.lower() == "referer" for k in headers):
                ref_base = page_url if _is_http_url(page_url) else raw_url
                parts = urllib.parse.urlsplit(ref_base)
                host = parts.netloc
                if "astalavr" in host:
                    headers["Referer"] = "https://astalavr.com/"
                    headers["Origin"] = "https://astalavr.com"
                else:
                    headers["Referer"] = ref_base if page_url and _is_http_url(page_url) else f"{parts.scheme}://{host}/"
                    headers["Origin"] = f"{parts.scheme}://{host}"
            if not any(k.lower() == "user-agent" for k in headers):
                headers["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"

            range_hdr = self.headers.get("Range")
            upstream_range = range_hdr
            if not upstream_range:
                upstream_range = "bytes=0-0" if self.command == "HEAD" else "bytes=0-"
            elif self.command == "HEAD" and upstream_range.endswith("-"):
                prefix = upstream_range.rstrip("-")
                upstream_range = f"{prefix}-{prefix.split('=')[-1]}"

            from ..servers.fetch import FetchClient, NullPacer
            client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)
            resp = None
            last_err = "Upstream rejected"
            try:
                resp = client.fetch(raw_url, timeout=12.0, range_header=upstream_range)
                ct = (resp.headers.get("Content-Type") or "").lower()
                if resp.status_code not in (200, 206) or ("text/html" in ct and not raw_url.split("?")[0].lower().endswith(".html")):
                    last_err = f"HTTP {resp.status_code} {ct}"
                    resp.close()
                    resp = None
            except Exception as exc:
                last_err = str(exc)
                resp = None

            if resp is None:
                if fallback_dummy:
                    from ..servers.mp4_hls_slicer import generate_white_mp4_bytes
                    d_bytes = generate_white_mp4_bytes(5.0)
                    if d_bytes:
                        self._serve_mp4_bytes(d_bytes, dummy_hdr=True)
                        return
                self._send_stream_error(502, f"Upstream rejected media request: {last_err}", reason="upstream_rejected")
                return

            try:
                cr = resp.headers.get("Content-Range", "")
                cr_match = re.search(r"bytes\s+(\d+)-(\d+)/(\d+)$", cr)
                if cr_match:
                    range_len = int(cr_match.group(2)) - int(cr_match.group(1)) + 1
                    total_len = cr_match.group(3)
                else:
                    tot_m = re.search(r"/(\d+)$", cr)
                    total_len = tot_m.group(1) if tot_m else ""
                    range_len = None

                body = iter(resp.iter_content(65536)) if self.command != "HEAD" else iter(())
                head, wrapped_at, kind = b"", 0, ""
                if upstream_range == "bytes=0-":
                    pictures = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8")
                    for chunk in body:
                        head += chunk
                        if len(head) >= 4 and (not head.startswith(pictures) or len(head) >= 8192):
                            break
                    if head.startswith(pictures):
                        kind, at = media_signature(head)
                        wrapped_at = max(0, at)

                send_partial = bool(range_hdr and (resp.status_code == 206 or cr))
                if wrapped_at:
                    self.send_response(200)
                    full = total_len or resp.headers.get("Content-Length", "")
                    if str(full).isdigit():
                        self.send_header("Content-Length", str(int(full) - wrapped_at))
                elif send_partial:
                    self.send_response(206)
                    if cr:
                        self.send_header("Content-Range", cr)
                    if range_len is not None:
                        self.send_header("Content-Length", str(range_len))
                    elif "Content-Length" in resp.headers:
                        self.send_header("Content-Length", resp.headers["Content-Length"])
                else:
                    self.send_response(200)
                    if total_len:
                        self.send_header("Content-Length", total_len)
                    elif "Content-Length" in resp.headers:
                        self.send_header("Content-Length", resp.headers["Content-Length"])

                ctype = resp.headers.get("Content-Type", "video/mp4")
                if wrapped_at:
                    ctype = "video/mp2t" if kind == "ts" else "video/mp4"
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "none" if wrapped_at else "bytes")
                self._send_stream_cors()
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(head[wrapped_at:])
                    for chunk in body:
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                if resp is not None:
                    resp.close()

        def _seek_by_recast(self, t):
            """A cast whose stream can't be moved through (hls-ts: one live-style TS of a finished video)
            seeks by re-casting at the new time, through the same path as /tune. True when handled."""
            rec = read_session() or {}
            if rec.get("seek_via") != "recast":
                return False
            strategy = rec.get("strategy") or state_mgr.state.strategy or ""
            target_t = max(0.0, float(t))
            recast_url = ""
            if state_mgr.playlist.count > 1:
                item, local_t = state_mgr.playlist.get_item_at(target_t)
                if item:
                    recast_url = item.url or item.media_url
                    target_t = local_t
            log(f"control: seek -> re-cast {strategy} at {int(target_t)}s (its stream can't be moved through)")
            tune_payload = {"strategy": strategy, "start_at": target_t, "params": rec.get("params") or {}}
            if recast_url:
                tune_payload["url"] = recast_url
            self._tune({}, json.dumps(tune_payload))
            return True

        def _seek(self, q):
            raw_pos = (q.get("pos", [""])[0] or q.get("at", ["0"])[0]).strip()
            try:
                pos = float(raw_pos)
            except (ValueError, TypeError):
                pos = 0.0
            if self._seek_by_recast(pos):
                return
            player = state_mgr.get_player()
            res = player.seek(pos)
            if not res.ok:
                state_mgr.set_last_error(res)
            self._json(res.to_dict())

        def _rewind(self, q):
            alive, snap = state_mgr.get_snap()
            if not alive or not state_mgr.state.url:
                self._json({"ok": False, "error": "not casting"})
                return
            # The popup sends live=1 (back to the edge), seek=1&t= (a moment of this cast's own timeline),
            # behind= (re-anchor a replay) or bare t= (switch onto a recording). The Cast driver reads
            # {"go": "seek"|"live"}; replay and recording switching aren't on this branch yet.
            def _num(key):
                try:
                    return max(0.0, float((q.get(key, [""])[0]) or 0))
                except ValueError:
                    return 0.0
            req = {}
            if (q.get("live", [""])[0]).strip():
                req = {"go": "live"}
            elif (q.get("seek", [""])[0]).strip() or (q.get("at", [""])[0]).strip():
                if (read_session() or {}).get("seek", "none") == "none":
                    log("control: seek refused: this cast declared no timeline of its own", logging.WARNING)
                    self._json({"ok": False, "error": "this cast can't be moved through"})
                    return
                req = {"go": "seek", "t": _num("t") if (q.get("t", [""])[0]).strip() else _num("at")}
            elif (q.get("behind", [""])[0]).strip() or (q.get("t", [""])[0]).strip():
                log(f"control: rewind {dict((k, v[0]) for k, v in q.items())} needs replay/recording "
                    "switching, which this branch doesn't implement yet", logging.WARNING)
                self._json({"ok": False, "error": "replay/recording switching isn't available yet"})
                return
            if not req:
                self._json({"ok": False, "error": "missing rewind target"})
                return
            if req["go"] == "seek" and self._seek_by_recast(req["t"]):
                return
            if state_mgr.state.kind == TransportProtocol.DLNA:
                # Nothing in a DLNA cast reads the ctl file: the renderer is asked directly.
                if req["go"] != "seek":
                    self._json({"ok": False, "error": "a DLNA cast has no live edge to return to"})
                    return
                log(f"control: rewind -> DLNA seek to {int(req['t'])}s")
                res = state_mgr.get_player().seek(req["t"])
                if not res.ok:
                    state_mgr.set_last_error(res)
                self._json(res.to_dict())
                return
            try:
                with open(PROXY_CTL_FILE, "w", encoding="utf-8") as f:
                    json.dump(req, f)
            except OSError as e:
                self._json({"ok": False, "error": f"ctl write failed: {e}"})
                return
            log(f"control: rewind -> {req}")
            self._json({"ok": True, **req})

        def _status(self, q):
            alive, snap = state_mgr.get_snap()
            if not alive and state_mgr.state.url and state_mgr.state.device:
                rec_chk = read_session()
                if rec_chk and not rec_chk.get("recorded"):
                    rec_chk["recorded"] = True
                    _finalize_and_record_previous_attempt(state_mgr.state.url, state_mgr.state.device, wait_s=0.5)
            perror, perror_msg, pwarn = None, "", ""
            try:
                with open(PROXY_ERR_FILE, encoding="utf-8") as ef:
                    pe = json.load(ef)
                if pe.get("fatal", True):
                    if time.time() - pe.get("ts", 0) < 90:
                        perror, perror_msg = pe.get("code", 410), pe.get("msg", "")
                        last_c = load_last_cast()
                        if last_c and not pe.get("recorded"):
                            pe["recorded"] = True
                            save_failed_cast(last_c, reason=f"worker-error-{perror}", error=perror_msg or f"worker error {perror}")
                            log(f"control: [CAST FAILED] worker error {perror}: {perror_msg}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.WARNING)
                else:
                    pwarn = pe.get("msg", "")       # lasts the whole cast; cleared at the next /cast
            except Exception:
                pass

            # what the worker says it serves (core/session_record.py)
            rec = read_session() or {}
            _seekable = rec.get("seek", "") if rec.get("seek") not in (None, "", "none") else ""
            _active_strat = rec.get("strategy", "")

            _dvr_on = bool(alive and state_mgr.dvr_urls)
            if _dvr_on and not state_mgr.dvr_told:
                state_mgr.dvr_told = True
                log("control: offering rewind to the popup (recording resolved)")

            resp = {"ok": True, "casting": alive, "active": alive, **snap}
            if _active_strat and alive:
                resp["strategy"] = _active_strat
            if perror:
                resp["perror"] = perror
                if perror_msg:
                    resp["perror_msg"] = perror_msg
            if pwarn and alive:
                resp["pwarn"] = pwarn
            if _seekable and alive:
                resp["seekable"] = _seekable
            if rec:
                resp["result"] = rec.get("result", "starting" if alive else "stopped")
                resp["evidence"] = rec.get("evidence", "")
                resp["metrics"] = rec.get("metrics", {})
                resp["pinned_by"] = rec.get("pinned_by", "")
            if rec and alive:
                resp["session"] = {k: rec.get(k) for k in ("adapter", "strategy", "timeline", "rendition",
                                                           "forced", "window_s", "duration", "pinned", "pinned_by")}
            if _dvr_on:
                resp["dvr"] = True
            if rec.get("current_track") is not None:
                resp["current_track"] = int(rec.get("current_track", 0))
                state_mgr.state.current_track = int(rec.get("current_track", 0))
            if rec.get("current_title"):
                resp["current_track_title"] = str(rec.get("current_title"))
                state_mgr.state.current_track_title = str(rec.get("current_title"))

            player = state_mgr.get_player()
            resp["capabilities"] = sorted([
                c.value if hasattr(c, "value") else str(c)
                for c in player.capabilities
            ])
            last_err = state_mgr.get_last_error()
            if last_err:
                resp["last_error"] = last_err.to_dict()
            from .device_lock import get_lock
            resp["lock"] = get_lock()
            try:
                from ..servers.media_server import get_media_server_info
                resp["share"] = get_media_server_info()
            except Exception:
                pass
            try:
                m = resp.get("metrics") or {}
                if resp.get("casting") and resp.get("seekable") == "vod" and float(m.get("t") or 0) > 0:
                    from .resume import note as _resume_note
                    dur = float((resp.get("session") or {}).get("duration") or 0) or float(m.get("dur") or 0)
                    _resume_note(state_mgr.state.url, float(m["t"]), dur)
            except Exception:
                pass

            self._json(resp)

        def _ping(self, q):
            pg = (q.get("pg", [""])[0]).strip()
            if pg and pg != _PAGE_NOTE.get("last"):
                _PAGE_NOTE["last"] = pg
                log(f"control: page reports live/behind/window {pg[:90]}")
            resp = {"ok": True, "pong": True, "version": HELPER_VERSION}
            up = get_update_state()
            if up.get("latest"):
                resp["latest"] = up["latest"]
                if up.get("min_ext"):
                    resp["min_ext"] = up["min_ext"]
            resp["auto_update"] = up.get("auto_update", False)
            if up.get("auto_update_off"):
                resp["auto_update_off"] = up["auto_update_off"]
            if up.get("updated"):
                resp["updated"] = up["updated"]
            if up.get("update_failed"):
                resp["update_failed"] = up["update_failed"]
            if up.get("update_ready"):
                resp["update_ready"] = up["update_ready"]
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

        def _logs_config_get(self, q):
            self._json({"ok": True, "level": LogManager.get_level()})

        def _profiles(self, q):
            self._json({"ok": True, "profiles": DeviceProfileRegistry.list_profiles()})

        def _strategies(self, q):
            from ..strategies import REGISTRY
            strats = [{"id": "auto", "name": "Auto (recommended)"}] + [{"id": s.id, "name": s.label} for s in REGISTRY]
            self._json({"ok": True, "strategies": strats, "active": state_mgr.state.strategy or "auto"})

        def _options(self, q):
            url = (q.get("url", [""])[0]).strip() or state_mgr.state.url or ""
            device = (q.get("device", [""])[0]).strip() or state_mgr.state.device or ""
            dev_info = peek_device_by_host(device) if device else None
            model_name = ""
            if dev_info:
                model_name = dev_info.get("model", "") or dev_info.get("name", "")
            elif state_mgr.state.cast_model:
                model_name = state_mgr.state.cast_model
            elif state_mgr.state.cast_name:
                model_name = state_mgr.state.cast_name

            _kind = (dev_info or {}).get("kind") or (state_mgr.state.kind.value if state_mgr.state.url else "")
            caps = DeviceCaps(model=model_name, transport="cast" if _kind == "cast" else ("dlna" if _kind else ""))

            alive, snap = state_mgr.get_snap()
            current_data = {
                "url": state_mgr.state.url or url,
                "device": state_mgr.state.device or device,
                "strategy": state_mgr.state.strategy or (snap.get("strategy", "") if isinstance(snap, dict) else "") or "auto",
                "quality": state_mgr.state.quality or "best",
                "profile": getattr(caps.profile, "name", "") if caps.profile else model_name,
                "media_url": state_mgr.state.media_url or "",
                "title": state_mgr.state.title or "",
            }

            # the Source the last cast of this page was chosen from (the control server probed it); for a
            # page not cast yet, resolve the Source without corrupting last_src
            source = last_src["src"] if (last_src["src"] is not None and last_src["url"] == url) else None
            # Before a cast, the page alone can't be resolved for a site whose stream needs the
            # captured address and headers (hanime, vrporn): probe what the extension captured.
            media = (q.get("media", [""])[0]).strip()
            try:
                medias = json.loads((q.get("medias", [""])[0]).strip() or "[]")
            except Exception:
                medias = []
            medias = [m for m in medias if isinstance(m, str) and m.startswith(("http://", "https://"))] \
                if isinstance(medias, list) else []
            if not media.startswith(("http://", "https://")):
                media = ""
            if source is None and (medias or media):
                ckey = "media:" + (medias[0] if medias else media)
                cached = _options_cache.get(ckey)
                if cached and (time.time() - cached[1] < 60.0):
                    source = cached[0]
                else:
                    try:
                        hmap = _headers_list_to_map(parse_replay_headers(q.get("headers", [""])[0]))
                        cand = probe_source(medias or [media], hmap)
                        if cand is not None and cand.url:
                            source = cand
                            _options_cache[ckey] = (cand, time.time())
                    except Exception as e:
                        log(f"control: options probe of the captured stream failed: {e}", logging.DEBUG)
            if source is None and url and not (medias or media):
                # only when the browser found no stream: resolving fetches the page itself
                now = time.time()
                cached = _options_cache.get(url)
                if cached and (now - cached[1] < 60.0):
                    source = cached[0]
                else:
                    try:
                        resolved = ResolverRegistry.resolve(url, hmap=None, caps=caps)
                        if resolved:
                            source = resolved[0]
                            _options_cache[url] = (source, now)
                    except Exception:
                        pass
            self._json(build_options_schema(source, caps, current_data, url=url, device=device))

        def _tune(self, q, body):
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    parsed = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) else v for k, v in parsed.items()}
            if not data and q:
                data = {k: v[0] if isinstance(v, list) else v for k, v in q.items()}

            alive, snap = state_mgr.get_snap()
            if not state_mgr.state.url and not data.get("url"):
                self._json({"ok": False, "error": "not casting and no url provided"})
                return

            url = (data.get("url") or state_mgr.state.url or "").strip()
            device = (data.get("device") or state_mgr.state.device or "").strip()
            if _refuse_locked(self, device):
                return
            strategy = (data.get("strategy") or state_mgr.state.strategy or "").strip()
            profile = (data.get("profile") or "").strip()
            rendition = (data.get("rendition") or data.get("quality") or "").strip()
            resume = (data.get("resume") or "position").strip().lower()
            force_hls = bool(data.get("force_hls") or ("force_hls" in data.get("force", [])))
            params = data.get("params", {})
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except Exception:
                    params = {}
            if not isinstance(params, dict):
                params = {}
            for k, v in data.items():
                if k not in ("url", "device", "strategy", "profile", "rendition", "quality", "resume", "force", "force_hls", "start_at", "source", "save", "params"):
                    if k not in params:
                        params[k] = v

            dev_info = peek_device_by_host(device) if device else None
            model_name = profile or (dev_info.get("model", "") if dev_info else "") or state_mgr.state.cast_model or (dev_info.get("name", "") if dev_info else "") or state_mgr.state.cast_name
            _kind = (dev_info or {}).get("kind") or (state_mgr.state.kind.value if state_mgr.state.url else "")
            tune_caps = DeviceCaps(model=model_name, transport="cast" if _kind == "cast" else ("dlna" if _kind else ""))

            source_idx = data.get("source")
            if source_idx is not None:
                if (last_src.get("src") is None or last_src.get("url") != url) and url:
                    cached = _options_cache.get(url)
                    if cached and (time.time() - cached[1] < 60.0):
                        last_src.update(url=url, src=cached[0], primary_src=cached[0], caps=tune_caps, from_page=False, params={})
                    else:
                        try:
                            resolved = ResolverRegistry.resolve(url, hmap=None, caps=tune_caps)
                            if resolved:
                                last_src.update(url=url, src=resolved[0], primary_src=resolved[0], caps=tune_caps, from_page=False, params={})
                        except Exception:
                            pass
                if last_src.get("src") is not None and last_src.get("url") == url:
                    primary = last_src.get("primary_src") or last_src["src"]
                    last_src["primary_src"] = primary
                    all_sources = [primary] + list(primary.alternates)
                    try:
                        s_idx = int(source_idx)
                        if 0 <= s_idx < len(all_sources):
                            sel_src = all_sources[s_idx]
                            last_src["src"] = sel_src
                            last_src["source_idx"] = s_idx
                            state_mgr.state.media_url = sel_src.url
                            log(f"control: selected alternate source [{s_idx}] {sel_src.resolver}: {sel_src.describe()}")
                    except (ValueError, TypeError):
                        pass

            if strategy and strategy != "auto":
                # the same accepts() the worker's selector calls; a strategy that says no runs only when forced
                from ..strategies import get as get_strategy
                st = get_strategy(strategy)
                if st is None:
                    self._json({"ok": False, "error": f"unknown strategy '{strategy}'"})
                    return
                _src = last_src["src"] if last_src["url"] == url else None
                ok, why = st.accepts(_src, last_src["caps"] or DeviceCaps(model=state_mgr.state.cast_model))
                forced = strategy in (data.get("force") or [])
                if not ok and not forced:
                    log(f"control: tune refused: {strategy} says: {why}", logging.WARNING)
                    self._json({"ok": False, "error": f"{strategy}: {why}", "forceable": True})
                    return
                unknown = sorted(set(params) - {p.id for p in st.params})
                if unknown:
                    self._json({"ok": False, "error": f"{strategy} has no parameter {', '.join(unknown)}"})
                    return
                log(f"control: tune -> {strategy}" + (" (FORCED: " + why + ")" if not ok else "")
                    + (f" params={params}" if params else ""))

            start_at = -1.0
            if "start_at" in data:
                try:
                    start_at = float(data["start_at"])
                except (ValueError, TypeError):
                    start_at = -1.0
            elif resume == "start":
                start_at = 0.0
            elif resume == "live":
                start_at = -1.0
            elif resume == "position" and alive:
                try:
                    sess_rec = read_session() or {}
                    m_t = float((sess_rec.get("metrics") or {}).get("t", 0.0) or 0.0)
                    if m_t > 0:
                        start_at = round(m_t, 2)
                    else:
                        player = state_mgr.get_player()
                        st = player.get_status()
                        if st.current_time > 0:
                            start_at = round(st.current_time, 2)
                except Exception as e:
                    log(f"control: error reading position for tune: {e}")

            if alive:
                try:
                    player = state_mgr.get_player()
                    player.stop()
                except Exception as e:
                    log(f"control: tune stop error: {e}")
                time.sleep(0.4)

            if strategy:
                state_mgr.state.strategy = strategy
            if rendition:
                state_mgr.state.quality = _safe_quality(rendition)
            if profile:
                state_mgr.state.cast_model = profile
                state_mgr.state.profile = profile

            if data.get("save"):
                combo = {
                    "strategy": state_mgr.state.strategy,
                    "quality": state_mgr.state.quality,
                    "profile": profile,
                    "params": params,
                }
                save_tuning_combo(url, device or state_mgr.state.device or "", combo)

            cast_dict = {
                "uuid": state_mgr.state.cast_uuid,
                "port": state_mgr.state.cast_port,
                "model": profile or state_mgr.state.cast_model,
                "name": state_mgr.state.cast_name,
            }

            state_mgr.set_grace(12.0)
            epoch = state_mgr.bump_epoch()

            sc = get_tuning_combo(url, device or state_mgr.state.device or "")
            pinned_by = "saved" if (sc and strategy and strategy == sc.get("strategy")) else "tune"

            relaunch_current(
                u=url,
                d=device,
                qy=state_mgr.state.quality,
                media=state_mgr.state.media_url,
                headers=[f"{k}={v}" for k, v in state_mgr.state.headers.items()],
                kind=state_mgr.state.kind.value,
                cast=cast_dict,
                title=state_mgr.state.title,
                profile=profile,
                strategy=strategy,
                force_hls=force_hls,
                start_at=start_at,
                params=params,
                pinned_by=pinned_by,
            )

            log(f"control: re-cast {url[:60]} -> {device or 'default'} (strategy={strategy}, start_at={start_at}s"
                + (f", params={params}" if params else "") + ")")
            self._json({
                "ok": True,
                "recast": True,
                "strategy": state_mgr.state.strategy,
                "start_at": start_at,
                "quality": state_mgr.state.quality,
            })

        def _attempts(self, q):
            url = (q.get("url", [""])[0]).strip() or state_mgr.state.url or ""
            device = (q.get("device", [""])[0]).strip() or state_mgr.state.device or ""
            key = tuning_key(extract_site_domain(url), device)
            attempts = get_attempts(url, device)
            self._json({"ok": True, "key": key, "attempts": attempts})

        def _saved_get(self, q):
            site = (q.get("site", [""])[0] or q.get("url", [""])[0]).strip()
            device = (q.get("device", [""])[0] or q.get("profile", [""])[0]).strip()
            if not site and state_mgr.state.url:
                site = state_mgr.state.url
            if not device and state_mgr.state.device:
                device = state_mgr.state.device
            combo = get_tuning_combo(site, device)
            self._json({"ok": True, "site": site, "device": device, "combo": combo})

        def _saved_post(self, q, body):
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    parsed = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) else v for k, v in parsed.items()}
            if not data and q:
                data = {k: v[0] if isinstance(v, list) else v for k, v in q.items()}
            site = (data.get("site") or data.get("url") or state_mgr.state.url or "").strip()
            device = (data.get("device") or data.get("profile") or state_mgr.state.device or state_mgr.state.name or "").strip()
            combo = data.get("combo") or {
                k: v for k, v in data.items() if k not in ("site", "url", "device", "profile")
            }
            if isinstance(combo, dict) and isinstance(combo.get("params"), str):
                try:
                    combo["params"] = json.loads(combo["params"])
                except Exception:
                    pass
            if not site or not device:
                self._json({"ok": False, "error": "site and device required"}, 400)
                return
            save_tuning_combo(site, device, combo)
            self._json({"ok": True, "saved": True, "site": site, "device": device, "combo": combo})

        def _saved_delete(self, q, body):
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    parsed = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) else v for k, v in parsed.items()}
            if not data and q:
                data = {k: v[0] if isinstance(v, list) else v for k, v in q.items()}
            site = (data.get("site") or data.get("url") or (q.get("site", [""])[0] if q else "") or state_mgr.state.url or "").strip()
            device = (data.get("device") or data.get("profile") or (q.get("device", [""])[0] if q else "") or state_mgr.state.device or state_mgr.state.name or "").strip()
            if not site or not device:
                self._json({"ok": False, "error": "site and device required"}, 400)
                return
            deleted = delete_tuning_combo(site, device)
            self._json({"ok": True, "deleted": deleted, "site": site, "device": device})

        def _site_allow_post(self, q, body):
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    parsed = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) else v for k, v in parsed.items()}
            if not data and q:
                data = {k: v[0] if isinstance(v, list) else v for k, v in q.items()}
            site = (data.get("site") or data.get("url") or "").strip()
            tag = (data.get("tag") or "").strip()
            remove = bool(data.get("remove") or data.get("action") in ("remove", "delete"))
            if not site:
                self._json({"ok": False, "error": "site is required"}, 400)
                return
            from ..config.loader import get_settings, update_site_allow_config
            from ..strategies import extract_site
            site_norm = extract_site(site) or site.lower().strip()
            if site_norm.startswith("www."):
                site_norm = site_norm[4:]
            settings = get_settings()
            cfg_path = settings.config_file
            try:
                update_site_allow_config(cfg_path, site_norm, tag, remove=remove)
            except ValueError as ve:
                self._json({"ok": False, "error": str(ve)}, 400)
                return
            new_settings = get_settings(reload=True)
            self._json({"ok": True, "site": site_norm, "tag": tag, "site_allow": new_settings.site_allow})

        def _site_allow_delete(self, q, body):
            data = {}
            if body:
                try:
                    data = json.loads(body)
                except Exception:
                    parsed = urllib.parse.parse_qs(body)
                    data = {k: v[0] if isinstance(v, list) else v for k, v in parsed.items()}
            if not data and q:
                data = {k: v[0] if isinstance(v, list) else v for k, v in q.items()}
            site = (data.get("site") or data.get("url") or (q.get("site", [""])[0] if q else "")).strip()
            tag = (data.get("tag") or (q.get("tag", [""])[0] if q else "")).strip()
            if not site:
                self._json({"ok": False, "error": "site is required"}, 400)
                return
            from ..config.loader import get_settings, update_site_allow_config
            from ..strategies import extract_site
            site_norm = extract_site(site) or site.lower().strip()
            if site_norm.startswith("www."):
                site_norm = site_norm[4:]
            settings = get_settings()
            cfg_path = settings.config_file
            try:
                update_site_allow_config(cfg_path, site_norm, tag, remove=True)
            except ValueError as ve:
                self._json({"ok": False, "error": str(ve)}, 400)
                return
            new_settings = get_settings(reload=True)
            self._json({"ok": True, "deleted": True, "site": site_norm, "tag": tag, "site_allow": new_settings.site_allow})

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

        def _settings(self, q):
            v = (q.get("auto_update", [""])[0]).strip()
            if v in ("0", "1"):
                set_auto_update_setting(v == "1")
            dom_rules = {
                "download_selectors": [
                    "#dload a",
                    "a[href*='/dload/']",
                    "a[href*='/download/']",
                    "a[data-quality]",
                    "a[data-res]",
                ],
                "player_variables": [
                    "flashvars",
                    "player_obj.flashvars",
                    "kvs_player.flashvars",
                ],
                "ignore_filename_patterns": [
                    "init", "preview", "previews", "heatmap", "thumb", "thumbs",
                    "thumbnail", "sprite", "sprites", "teaser", "hover", "poster"
                ],
            }
            self._json({
                "ok": True,
                "auto_update": get_auto_update_setting(),
                "supported_resolvers": ["kick.com", "twitch.tv", "youtube.com", "youtu.be"],
                "dom_rules": dom_rules,
            })

        def _update_now(self, q):
            ver, entry = update_ready()
            if not entry:
                check_latest_version()
                ver, entry = update_ready()
            if not entry:
                self._json({"ok": False, "error": _self_update_blocker() or "none"})
                return
            with state_mgr._lock:
                casting = bool(state_mgr.state.url)
            if casting or proxy_alive():
                self._json({"ok": False, "error": "casting"})
                return
            self._json({"ok": True, "version": ver})
            threading.Thread(target=lambda: (time.sleep(0.3), install_update(ver, entry, asked=True)),
                             daemon=True).start()

        def _quit(self, q):
            self._json({"ok": True, "quitting": True})

            def _shutdown():
                time.sleep(0.3)
                try:
                    dev = state_mgr.state.device
                    kind = state_mgr.state.kind.value
                    cinfo = {
                        "uuid": state_mgr.state.cast_uuid,
                        "port": state_mgr.state.cast_port,
                        "model": state_mgr.state.cast_model,
                        "name": state_mgr.state.cast_name,
                    }
                    state_mgr.reset()
                    if kind == "cast" and dev:
                        cast_quit(dev, cinfo.get("port"), cinfo.get("uuid"), cinfo.get("model"), cinfo.get("name"))
                    kill_previous_proxy()
                    _safe_unlink(PIDFILE)
                except Exception:
                    pass
                _SHUTDOWN_EVENT.set()
                try:
                    threading.Thread(target=server.shutdown, daemon=True, name="slc-quit-shutdown").start()
                except Exception:
                    pass
                def _force_exit():
                    time.sleep(2.0)
                    os._exit(0)
                threading.Thread(target=_force_exit, daemon=True, name="slc-force-exit").start()

            threading.Thread(target=_shutdown, daemon=True, name="slc-quit-worker").start()

    def _dev_loop():
        while not _SHUTDOWN_EVENT.is_set():
            try:
                _refresh_devices()
            except Exception:
                pass
            if _SHUTDOWN_EVENT.wait(timeout=25):
                break

    def _idle_for_update():
        with state_mgr._lock:
            casting = bool(state_mgr.state.url)
        return (not casting and not proxy_alive()
                and time.monotonic() - _ACTIVITY["at"] >= UPDATE_IDLE_SECS)

    def _link_watch_loop():
        """Steps the cast's quality down once the proxy reports that the TV takes less than it
        needs, and records the step for the popup; a quality the viewer picked is left alone."""
        while not _SHUTDOWN_EVENT.is_set():
            time.sleep(2)
            try:
                with open(PROXY_LINK_FILE, encoding="utf-8") as f:
                    info = json.load(f)
            except (OSError, ValueError):
                continue
            _safe_unlink(PROXY_LINK_FILE)
            try:
                if info.get("pid") != _read_pidfile() or time.time() - float(info.get("ts", 0)) > 120:
                    continue
                with state_mgr._lock:
                    if not state_mgr.state.url or state_mgr.state.hold or state_mgr.state.kind != TransportProtocol.CAST:
                        continue
                    snap = {
                        "url": state_mgr.state.url,
                        "quality": state_mgr.state.quality,
                        "media": state_mgr.state.media_url,
                        "ladder": getattr(state_mgr.state, "ladder", {}),
                        "epoch": state_mgr.epoch,
                        "device": state_mgr.state.device,
                        "name": state_mgr.state.name,
                        "title": state_mgr.state.title,
                        "kind": state_mgr.state.kind.value if hasattr(state_mgr.state.kind, "value") else str(state_mgr.state.kind),
                        "cast": {
                            "uuid": state_mgr.state.cast_uuid,
                            "port": state_mgr.state.cast_port,
                            "model": state_mgr.state.cast_model,
                            "name": state_mgr.state.cast_name,
                        },
                        "headers": state_mgr.state.headers,
                        "profile": state_mgr.state.profile,
                        "strategy": state_mgr.state.strategy,
                    }
                to, to_media, now = _lower_quality(snap)     # may resolve the page: outside the lock
                with state_mgr._lock:
                    if state_mgr.epoch != snap["epoch"] or state_mgr.state.hold:
                        continue
                    note = {"from": now, "to": to, "mbps": info.get("mbps"), "need": info.get("need")}
                    if to:
                        log(f"control: the TV takes {info.get('mbps')} Mb/s and {now} needs {info.get('need')}: "
                            f"stepping down to {to}")
                        state_mgr.state.quality = to
                        state_mgr.state.auto_note = note
                        if to_media:
                            state_mgr.state.media_url = to_media
                        relaunch_current(
                            u=state_mgr.state.url,
                            d=state_mgr.state.device,
                            qy=to,
                            media=to_media or state_mgr.state.media_url,
                            headers=state_mgr.state.headers,
                            kind=state_mgr.state.kind.value if hasattr(state_mgr.state.kind, "value") else str(state_mgr.state.kind),
                            cast=snap["cast"],
                            title=state_mgr.state.title,
                            profile=state_mgr.state.profile,
                            strategy=state_mgr.state.strategy,
                            hold=False,
                        )
                    else:
                        log(f"control: the TV takes {info.get('mbps')} Mb/s and {now} needs {info.get('need')}; "
                            f"nothing below it to step down to")
                        state_mgr.state.auto_note = note
                        save_cast_state(state_mgr.state.to_dict(), state_mgr.grace_until)
            except Exception as e:
                log(f"control: quality step failed: {type(e).__name__}: {str(e)[:80]}")

    threading.Thread(target=_dev_loop, daemon=True).start()
    threading.Thread(target=update_check_loop, args=(_idle_for_update, _SHUTDOWN_EVENT), daemon=True).start()
    threading.Thread(target=_refresh_ytdlp_loop, daemon=True).start()
    threading.Thread(target=_link_watch_loop, daemon=True).start()

    try:
        from ..servers.media_server import start_media_server
        start_media_server()
    except Exception as e_ms:
        log(f"control: media server startup error: {e_ms}", logging.WARNING)

    server = ThreadingHTTPServer(("127.0.0.1", port), RequestHandler)
    log(f"control server on http://127.0.0.1:{port}  (/cast?url=  /stop  /ping  /devices)")

    def _sig_handler(signum, frame):
        log(f"control: received signal {signum}; shutting down gracefully")
        _SHUTDOWN_EVENT.set()
        threading.Thread(target=server.shutdown, daemon=True, name="slc-control-shutdown").start()

    if threading.current_thread() is threading.main_thread():
        try:
            signal.signal(signal.SIGTERM, _sig_handler)
            signal.signal(signal.SIGINT, _sig_handler)
        except (ValueError, OSError, AttributeError):
            pass

    try:
        server.serve_forever()
    finally:
        _SHUTDOWN_EVENT.set()
        try:
            screen_hub.stop_all("shutdown")
        except Exception:
            pass
        try:
            from ..servers.media_server import stop_media_server
            stop_media_server()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        log("control: server stopped cleanly")
