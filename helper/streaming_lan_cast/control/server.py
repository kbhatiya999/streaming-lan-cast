"""Control server daemon handling HTTP requests from the browser extension."""

import html
import http.server
import json
import logging
import os
import re
import secrets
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
    PIDFILE,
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
from ..media.probe import probe as probe_source
from ..media.renditions import choose
from ..servers import (
    ThreadingHTTPServer,
)
from ..utils import (
    _pid_is_proxy,
    _read_pidfile,
    _redact_url,
    _rotate_log_on_version_change,
    _safe_unlink,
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
_NET_PATHS = frozenset({"/cast", "/append", "/tune", "/options", "/qualities", "/recording", "/describe", "/retry", "/cast/retry"})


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
last_src = {"url": "", "src": None, "primary_src": None, "source_idx": 0, "caps": None, "from_page": False, "params": {}}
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
    AppLifecycle.bootstrap(process_type="daemon", require_token=True)
    note_update_outcome()

    if entrypoint:
        self_script = os.path.abspath(entrypoint)
    elif os.path.exists(sys.argv[0]) and sys.argv[0].endswith(".py"):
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
        if src.is_live:
            # a live stream is cast as the master (the receiver adapts and pairs separate audio), or as
            # the chunklist the page's player was riding, which carries the params the host requires
            target = src.playing_url or src.url
        d = src.to_dict()
        d["auth"]["headers"] = {}
        if from_page and src.timeline.kind == "unknown":
            d["timeline"]["kind"] = "vod"      # a page-ladder stream is a video page's recording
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
        last_src.update(url=url, src=src, primary_src=last_src.get("primary_src") or src, caps=caps, from_page=from_page, params=dict(params or {}))
        return target, quality, True

    def relaunch_current(
        u, d, qy, media, headers, kind="dlna", cast=None, title="",
        profile="", strategy="", force_hls=False, start_at=-1.0, params=None, pinned_by="",
        hold=False,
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
            media, qy, ok = _handoff(u, last_src["src"], last_src["caps"], qy, last_src["from_page"],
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
            awake=True,
            meta=True,
            profile=profile,
            strategy=strategy,
            force_hls=force_hls,
            start_at=start_at if start_at >= 0 else None,
            params=effective_params,
            pinned_by=pinned_by,
            hold=hold,
        )
        spawn_proxy(extra, headers=headers, self_script=self_script)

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
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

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
            if path not in _NET_PATHS:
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
                    "/queue": self._queue_get,
                    "/share": self._share_get,
                    "/media_server": self._share_get,
                    "/stream": self._stream,
                    "/preview": self._stream,
                    "/cast/last": self._cast_last,
                    "/last_cast": self._cast_last,
                }.get(u.path)
                if handler:
                    handler(q)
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
                if length > 262144:
                    self._json({"ok": False, "error": "request too large"}, 413)
                    return
                body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
                if not self._vpn_gate(u.path):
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
            raw_h = (q.get("h", [""])[0]).strip()
            raw_urls = (q.get("urls", [""])[0]).strip()
            raw_lad = (q.get("ladder", [""])[0]).strip()
            ldiag = (q.get("ldiag", [""])[0]).strip()
            # the target device, when the popup names it: each quality then says if it can play there
            device = (q.get("device", [""])[0]).strip()
            caps = None
            if device:
                _dev = peek_device_by_host(device)
                caps = DeviceCaps(model=(_dev or {}).get("model", "") or (q.get("name", [""])[0]).strip() or device)
            res = resolve_qualities(qurl=qurl, raw_h=raw_h, raw_urls=raw_urls, raw_lad=raw_lad, ldiag=ldiag, caps=caps)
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
            _hold = (q.get("hold", [""])[0]).strip() == "1"       # the viewer picked this quality: never step it down
            _safe_unlink(PROXY_LINK_FILE)
            url = normalize_media_url((q.get("url", [""])[0]).strip())
            device = (q.get("device", [""])[0]).strip()
            if _refuse_locked(self, device):
                return
            name = (q.get("name", [""])[0]).strip()
            title = (q.get("title", [""])[0]).strip()
            quality = _safe_quality(q.get("quality", [""])[0])
            media = normalize_media_url((q.get("media", [""])[0]).strip())
            medias_raw = (q.get("medias", [""])[0]).strip()
            headers = parse_replay_headers(q.get("headers", [""])[0])
            items_raw = (q.get("items", [""])[0]).strip()
            queue_items = []
            if items_raw:
                try:
                    queue_items = json.loads(items_raw)
                except Exception:
                    queue_items = []

            if isinstance(queue_items, list) and len(queue_items) >= 1:
                it0 = queue_items[0]
                if not url:
                    url = it0.get("url", "")
                if not media:
                    media = it0.get("media", "")
                if not url and media:
                    url = media
                if not (url.startswith("http://") or url.startswith("https://")) and media:
                    url = media
                if not media and (url.startswith("http://") or url.startswith("https://")):
                    media = it0.get("media", "")
                if not headers and it0.get("headers"):
                    headers = parse_replay_headers(json.dumps(it0.get("headers", {})))
                if not title:
                    title = f"{it0.get('title', 'Video 1')} (+{len(queue_items)-1} more)" if len(queue_items) > 1 else it0.get("title", "Video 1")

                queue_mode = (q.get("mode", [""])[0] or q.get("queue_mode", [""])[0]).strip().lower()
                if not queue_mode:
                    queue_mode = "append" if (q.get("append_mode", ["0"])[0] in ("1", "true", "yes")) else "playlist"
                is_append_mode = (queue_mode == "append")

                if len(queue_items) > 1:
                    from ..config import PLAYLIST_FILE
                    from ..servers.media_server import save_queue_items
                    try:
                        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
                            json.dump({"items": queue_items, "mode": queue_mode}, f)
                        save_queue_items(queue_items)
                    except Exception as e:
                        log(f"control: error writing PLAYLIST_FILE: {e}", logging.WARNING)
                else:
                    from ..config import PLAYLIST_FILE
                    _safe_unlink(PLAYLIST_FILE)
            else:
                queue_mode = (q.get("mode", [""])[0] or q.get("queue_mode", [""])[0]).strip().lower()
                if not queue_mode:
                    queue_mode = "append" if (q.get("append_mode", ["0"])[0] in ("1", "true", "yes")) else "playlist"
                is_append_mode = (queue_mode == "append")
                from ..config import PLAYLIST_FILE
                _safe_unlink(PLAYLIST_FILE)

            medias = []
            src, from_page = None, False

            # The device's limits bound every automatic rendition pick below (media/renditions.py); for a
            # sniffed stream this layer picks the rendition and the worker casts it as is.
            _dev = peek_device_by_host(device) if device else None
            dev_caps = DeviceCaps(model=(_dev or {}).get("model", "") or name,
                                  transport="cast" if (_dev or {}).get("kind") == "cast" else "dlna")

            if media and not (media.startswith("http://") or media.startswith("https://")):
                media = ""

            if not url and media:
                url = media

            cast_snap = {
                "time": time.time(),
                "time_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
                "url": url,
                "device": device,
                "name": name,
                "title": title,
                "quality": quality,
                "media": media,
                "medias": medias_raw,
                "headers": headers,
                "items": queue_items,
                "strategy": (q.get("strategy", [""])[0]).strip(),
                "profile": (q.get("profile", [""])[0]).strip(),
                "status": "starting",
            }
            save_last_cast(cast_snap)

            target_label = name or (peek_device_by_host(device) or {}).get("name") or device or "default"
            log(f"control: [CAST] target='{target_label}' ({device}) quality={quality} strategy={cast_snap['strategy'] or 'auto'}")
            log(f"control: [CAST] page='{url}' title='{title}'")
            if media:
                log(f"control: [CAST] media='{media}'")
            if queue_items:
                log(f"control: [CAST] queue: {len(queue_items)} items ({', '.join(it.get('title', 'item') for it in queue_items[:3])}{'...' if len(queue_items) > 3 else ''})")
            if headers:
                hdr_map = _headers_list_to_map(headers)
                log(f"control: [CAST] headers: {list(hdr_map.keys())}")

            if not (url.startswith("http://") or url.startswith("https://") or media):
                err = "invalid URL: " + url[:60]
                save_failed_cast(cast_snap, reason="invalid-url", error=err)
                log(f"control: [CAST FAILED] {err}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.ERROR)
                self._json({"ok": False, "error": err})
                return

            # The page's own player may list one stream per height ({height: url}); that ladder is a
            # Source like any other, and the same chooser picks from it.
            picked_url = ""
            candidate_pool = []
            try:
                _lad = {int(k): normalize_media_url(v) for k, v in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
            except Exception:
                _lad = {}
            _lad = {h: u for h, u in _lad.items() if isinstance(u, str) and u.startswith(("http://", "https://"))}
            if _lad:
                page_src = Source(renditions=[Rendition(url=u, height=h, id=f"{h}p")
                                              for h, u in sorted(_lad.items(), reverse=True)])
                _pc = choose(page_src, dev_caps, quality)
                if _pc.rendition:
                    picked_url = _pc.rendition.url
                    log(f"control: page ladder {sorted(_lad, reverse=True)} -> {_pc.describe()}")

            if medias_raw or picked_url:
                try:
                    medias = json.loads(medias_raw) if medias_raw else []
                except Exception:
                    medias = []
                medias = [normalize_media_url(m) for m in medias if isinstance(m, str) and m.startswith(("http://", "https://"))]
                hmap = _headers_list_to_map(headers)

                # Prioritize candidate ladder URLs for verification
                if picked_url:
                    candidate_pool.append(picked_url)
                if _lad:
                    for h, u in sorted(_lad.items(), reverse=True):
                        if u not in candidate_pool:
                            candidate_pool.append(u)
                for m in medias:
                    if m not in candidate_pool:
                        candidate_pool.append(m)
                if media and media not in candidate_pool:
                    candidate_pool.append(media)

                # Probe candidates so 403 Forbidden CDN URLs fall back to playable rungs or deobfuscate scrambled tokens
                chosen_url = ""
                from ..media.deobfuscate import is_astala_url, deobfuscate_astala_url
                from ..media.probe import playlist_fetcher
                pf = playlist_fetcher()

                # If any candidate in candidate_pool is a scrambled AstalaVR URL, test and deobfuscate if needed
                verified_pool = []
                for cand_u in candidate_pool:
                    try:
                        resp = pf.fetch(cand_u, headers=hmap, range_header="bytes=0-100", timeout=3)
                        if resp is not None and resp.status_code in (200, 206):
                            resp.close()
                            verified_pool.append(cand_u)
                            if not chosen_url:
                                chosen_url = cand_u
                            continue
                        if resp is not None:
                            resp.close()
                    except Exception as e_pf:
                        log(f"control: probe candidate {cand_u[:50]} error: {e_pf}")

                    # If candidate failed (e.g. 403), check if it can be deobfuscated
                    if is_astala_url(cand_u):
                        deob_u = deobfuscate_astala_url(cand_u)
                        if deob_u != cand_u:
                            try:
                                resp2 = pf.fetch(deob_u, headers=hmap, range_header="bytes=0-100", timeout=3)
                                if resp2 is not None and resp2.status_code in (200, 206):
                                    resp2.close()
                                    log(f"control: candidate deobfuscated successfully: {deob_u[:50]} (HTTP {resp2.status_code})")
                                    verified_pool.append(deob_u)
                                    if not chosen_url:
                                        chosen_url = deob_u
                                    continue
                                if resp2 is not None:
                                    resp2.close()
                            except Exception as e_deob:
                                log(f"control: probe deobfuscated candidate error: {e_deob}")

                    log(f"control: candidate {cand_u[:50]} not accessible; skipping")

                if verified_pool:
                    candidate_pool = verified_pool
                    if not chosen_url:
                        chosen_url = candidate_pool[0]
                elif candidate_pool:
                    chosen_url = candidate_pool[0]

                if chosen_url:
                    cand = probe_source([chosen_url], hmap, probe_media=False)
                    if cand.url and cand.castable:
                        src, from_page = cand, True
                        media = chosen_url
                if src is None and medias:
                    src = probe_source(medias, hmap)
                if src is None and media:
                    src = probe_source([media], hmap)

            hmap = _headers_list_to_map(headers)
            if src is None and media and not medias:
                # The browser already found the stream: probe that, with the browser's headers. The page
                # itself is never fetched by us (no resolver, no streamlink run against the site): a
                # second, non-browser client reading the page is exactly what a site can notice.
                log("control: casting the stream the browser found; the page isn't fetched")
                try:
                    src = probe_source([media], hmap)
                except Exception as e:
                    log(f"control: probe of the captured stream failed: {type(e).__name__}", logging.WARNING)

            # If media was passed but probed as not-media (e.g. it was an HTML page), fall back to resolving url
            if src is not None and not src.castable and src.reason == "not-media" and url:
                log(f"control: media is not a direct media stream ({_redact_url(media)[:60]}); attempting page resolution on {url[:60]}")
                src = None
                media = ""

            if src is None and url and not media:
                try:
                    resolved = ResolverRegistry.resolve(url, hmap=hmap, caps=dev_caps, quality=quality)
                    if resolved:
                        src = resolved[0]
                        media = src.url
                except Exception:
                    pass
            if src is not None:
                if not src.url or not src.castable:
                    reason = src.reason or "unplayable"
                    _emsg = {
                        "obfuscated": "this server hides the video inside images - try another server",
                        "drm": "this stream is DRM-protected",
                        "not-media": "No castable video stream found on this page. Try playing the video first.",
                    }
                    err = _emsg.get(reason, f"stream not castable ({reason})")
                    save_failed_cast(cast_snap, reason=reason, error=err)
                    log(f"control: [CAST FAILED] rejected ({reason}): {err}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.ERROR)
                    self._json({"ok": False, "reason": reason, "error": err})
                    return
                media = src.url

            if not media and url:
                probe_res = probe_stream(url, headers=headers)
                reason = "not-media"
                err = "No castable video stream found on this page. Try playing the video first."
                if (isinstance(probe_res, dict) and probe_res.get("status") == "drm") or getattr(probe_res, "reason", "") == "drm":
                    reason = "drm"
                    err = "this stream is DRM-protected and cannot be cast"
                save_failed_cast(cast_snap, reason=reason, error=err)
                log(f"control: [CAST FAILED] {reason}: {err}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.ERROR)
                self._json({"ok": False, "reason": reason, "error": err})
                return

            if state_mgr.is_alive():
                _finalize_and_record_previous_attempt(state_mgr.state.url, state_mgr.state.device, wait_s=2.0)

            cast_info = peek_device_by_host(device) if device else None
            if cast_info and cast_info.get("unresponsive"):
                # it answers SSDP but not HTTP: a cast would hang on SetAVTransportURI
                err = f"{cast_info.get('name') or device} isn't responding: restart its player app"
                save_failed_cast(cast_snap, reason="unresponsive", error=err)
                log(f"control: [CAST FAILED] device unresponsive: {err}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.ERROR)
                self._json({"ok": False, "reason": "unresponsive", "error": err})
                return
            is_cast = bool(cast_info and cast_info.get("kind") == "cast")
            kind_proto = TransportProtocol.CAST if is_cast else TransportProtocol.DLNA

            dev_name = name or (cast_info.get("name") if cast_info else "") or device
            dev_model = (cast_info.get("model") if cast_info else "") or ""
            explicit_profile = (q.get("profile", [""])[0]).strip()
            if explicit_profile and explicit_profile.lower() != "auto":
                target_profile = DeviceProfileRegistry.get(explicit_profile)
            else:
                target_profile = DeviceProfileRegistry.resolve(model=dev_model, name=dev_name)

            force_hls = (q.get("force_hls", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            strategy = (q.get("strategy", [""])[0]).strip()
            if isinstance(queue_items, list) and len(queue_items) > 1:
                if is_append_mode:
                    force_hls = True
                    if not strategy or strategy == "auto":
                        strategy = "proxied-hls"
                # Do not force proxied-hls if the device profile rejects fMP4 HLS playlists (e.g. 4XVR)
                elif getattr(target_profile, "hls_fmp4", True) or not getattr(target_profile, "file_fmp4", False):
                    force_hls = True
                    if not strategy or strategy == "auto":
                        strategy = "proxied-hls"
            saved_params = {}
            saved_pinned = False
            if strategy and strategy != "auto":
                # chosen in the picker's Tune drawer: its parameters ride along, checked like /tune's
                try:
                    explicit = json.loads(q.get("params", ["{}"])[0] or "{}")
                except Exception:
                    explicit = {}
                if isinstance(explicit, dict) and explicit:
                    from ..strategies import get as get_strategy
                    st = get_strategy(strategy)
                    unknown = sorted(set(explicit) - {p.id for p in st.params}) if st else []
                    if unknown:
                        err = f"{strategy} has no parameter {', '.join(unknown)}"
                        save_failed_cast(cast_snap, reason="invalid-params", error=err)
                        log(f"control: [CAST FAILED] {err}. Retry directly: .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed", logging.ERROR)
                        self._json({"ok": False, "error": err})
                        return
                    saved_params = explicit
                log(f"control: cast with chosen strategy {strategy}" + (f" params={saved_params}" if saved_params else ""))
            # the picker's Tune can choose Auto over a saved preset for this one cast
            skip_saved = (q.get("nosaved", ["0"])[0]).strip() in ("1", "true", "yes")
            if skip_saved:
                log("control: Auto chosen in Tune; the saved preset is skipped for this cast")
            if (not strategy or strategy == "auto") and not skip_saved:
                saved_combo = get_tuning_combo(url, device)
                if saved_combo:
                    strategy = saved_combo.get("strategy", "")
                    saved_params = saved_combo.get("params") or {}
                    if isinstance(saved_params, str):
                        try:
                            saved_params = json.loads(saved_params)
                        except Exception:
                            saved_params = {}
                    if not isinstance(saved_params, dict):
                        saved_params = {}
                    if not quality or quality == "best":
                        quality = saved_combo.get("quality", quality)
                    saved_pinned = True
                    tkey = tuning_key(extract_site_domain(url), device)
                    log(f"control: saved combo pinned for <{tkey}>: strategy={strategy}, quality={quality}, params={saved_params}")

            # the rendition is chosen now, after a saved preset may have supplied the quality
            source_file = ""
            if src is not None:
                media, quality, ok = _handoff(url, src, dev_caps, quality, from_page, saved_params,
                                             pinned_by="saved" if saved_pinned else "")
                source_file = SOURCE_FILE if ok else ""
            else:
                last_src.update(url="", src=None)

            # Pick up where this page's video was the last time it was cast, unless the cast says where
            # to start (start=, a recording's dvrstart=) or asks for the beginning (fromstart=1), or this
            # is a queued playlist cast.
            resume_at = None
            is_queue_cast = bool(queue_items) or q.get("queue", [""])[0] == "1"
            if not is_queue_cast:
                if q.get("start", [""])[0]:
                    try:
                        resume_at = float(q["start"][0])
                    except ValueError:
                        pass
                elif not (q.get("dvrstart", [""])[0] or q.get("fromstart", [""])[0]):
                    from .resume import point as _resume_point
                    resume_at = _resume_point(url)
                    if resume_at:
                        log(f"control: resuming at {int(resume_at) // 60}:{int(resume_at) % 60:02d} "
                            "(where this video was when it was last cast)")
            extra = build_cast_args(
                url=url,
                device=device,
                quality=quality,
                media="" if source_file else media,
                source_file=source_file,
                kind=kind_proto.value,
                cast_info=cast_info,
                title=title or url,
                headers=headers,
                awake=True,
                meta=True,
                profile=target_profile.name if target_profile != DeviceProfileRegistry._DEFAULT else "",
                force_hls=force_hls,
                strategy=strategy,
                start_at=resume_at,
                params=saved_params,
                pinned_by="saved" if saved_pinned else "",
                hold=_hold,
                queue_mode=queue_mode,
                fallback_media=json.dumps(candidate_pool) if candidate_pool else "",
            )

            state_mgr.state.queue_mode = queue_mode

            state_mgr.update_session(
                url=url,
                device=device,
                name=name or (cast_info.get("name") if cast_info else "") or device,
                title=title or url,
                quality=quality,
                kind=kind_proto,
                media_url=media,
                cast_uuid=cast_info.get("uuid") if is_cast else None,
                cast_port=cast_info.get("port", 8009) if is_cast else 8009,
                cast_model=cast_info.get("model", "") if is_cast else "",
                cast_name=cast_info.get("name", "") if is_cast else "",
                # headers are the replay list ('Name=Value'); a ':' split broke Referer/Origin values and
                # dropped the User-Agent, so every re-cast (Tune, quality) sent the CDN bad headers
                headers=_headers_list_to_map(headers),
                strategy=strategy,
                duration=float(getattr(getattr(src, "timeline", None), "duration", 0.0) or 0.0),
            )
            if isinstance(queue_items, list) and len(queue_items) >= 1:
                from ..core.playlist import AppendedPlaylist, PlaylistItem
                state_mgr.playlist = AppendedPlaylist()
                for q_idx, q_it in enumerate(queue_items):
                    u_it = q_it.get("url", "") or q_it.get("media", "")
                    m_it = q_it.get("media", "") or u_it
                    state_mgr.playlist.append(PlaylistItem(
                        index=q_idx,
                        url=u_it,
                        media_url=m_it,
                        title=q_it.get("title", f"Video {q_idx+1}"),
                        duration=float(q_it.get("duration", 0.0) or 0.0),
                        headers=q_it.get("headers", {}),
                    ))
                if is_append_mode:
                    state_mgr.state.duration = state_mgr.playlist.total_duration
                    state_mgr.state.queue_mode = "append"
                else:
                    state_mgr.state.duration = state_mgr.playlist.items[0].duration if state_mgr.playlist.items else 0.0
                    state_mgr.state.queue_mode = "playlist"
                state_mgr.state.playlist_count = state_mgr.playlist.count
                state_mgr.state.playlist = state_mgr.playlist.to_snap()
                state_mgr.state.current_track = 0
                state_mgr.state.current_track_title = state_mgr.playlist.items[0].title if state_mgr.playlist.items else ""
                save_cast_state(state_mgr.state.to_dict())
            state_mgr.state.hold = _hold
            state_mgr.state.auto_note = {}
            state_mgr.state.ladder = _lad
            state_mgr.state.profile = target_profile.name if target_profile != DeviceProfileRegistry._DEFAULT else ""
            ctrl = cast_info.get("control_url", "") if (cast_info and not is_cast) else ""
            if not ctrl and not is_cast and device:
                dev_peek = peek_device_by_host(device)
                ctrl = dev_peek.get("control_url", "") if dev_peek else ""
                if not ctrl:
                    ctrl = _dlna_control_for(device, "")
            active_player = create_player(
                kind=kind_proto.value,
                target=device,
                control_url=ctrl,
                port=cast_info.get("port", 8009) if (cast_info and is_cast) else 8009,
                uuid=cast_info.get("uuid", "") if (cast_info and is_cast) else "",
                model=cast_info.get("model", "") if (cast_info and is_cast) else "",
                name=cast_info.get("name", "") if (cast_info and is_cast) else "",
            )
            state_mgr.set_player(active_player)

            if len(state_mgr.playlist.items) > 1 and not is_cast and not is_append_mode:
                def _stage_initial_next(p):
                    for _ in range(10):
                        time.sleep(1.0)
                        rec = read_session() or {}
                        if rec.get("local_url"):
                            break
                    try:
                        nxt_url, nxt_title, nxt_meta = state_mgr._get_track_target(1)
                        p.set_next(nxt_url, nxt_title, meta=nxt_meta)
                        log(f"control: staged initial Track #2 '{nxt_title}' at {nxt_url} via SetNextAVTransportURI")
                    except Exception as e_stg:
                        log(f"control: stage initial Track #2 error: {e_stg}")
                threading.Thread(target=_stage_initial_next, args=(active_player,), daemon=True).start()

            state_mgr.set_grace(12.0)
            epoch = state_mgr.bump_epoch()

            spawn_proxy(extra, headers=headers, self_script=self_script)
            cast_snap.update({
                "status": "spawned",
                "strategy": strategy,
                "profile": target_profile.name if target_profile != DeviceProfileRegistry._DEFAULT else "",
                "media": media,
            })
            save_last_cast(cast_snap)
            log(f"control: cast {_redact_url(url)} -> {name or device or 'default'}")

            # Background thread to resolve title if missing
            if not title and url:
                def _title_worker(target_url, cur_epoch):
                    t = fetch_stream_title(target_url)
                    if t:
                        state_mgr.update_title(t, cur_epoch)
                threading.Thread(target=_title_worker, args=(url, epoch), daemon=True).start()

            self._json({
                "ok": True,
                "casting": True,
                "strategy": strategy,
                "title": title or url,
                "duration": state_mgr.state.duration,
                "playlist_count": state_mgr.state.playlist_count,
                "playlist": state_mgr.state.playlist,
            })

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
                    rec = read_session() or {}
                    loc_u = rec.get("local_url", "")
                    if loc_u:
                        p_split = urllib.parse.urlsplit(loc_u)
                        nxt_u = f"{p_split.scheme}://{p_split.netloc}/track/{idx}/live.m3u8"
                    else:
                        nxt_u = new_item.media_url or new_item.url
                    from ..drivers.dlna import didl_hls
                    m = didl_hls(nxt_u, new_item.title) if (loc_u or ".m3u8" in nxt_u) else None
                    player.set_next(nxt_u, new_item.title, meta=m)
                    log(f"control: staged track #{idx} '{new_item.title}' via SetNextAVTransportURI on {state_mgr.state.device}")
                except Exception as e_next:
                    log(f"control: set_next for track #{idx} error: {e_next}")

            log(f"control: appended video #{idx} '{title}' ({dur:.0f}s) to cast -> total {state_mgr.state.duration:.0f}s ({state_mgr.state.playlist_count} videos, mode={req_mode})")
            self._json({
                "ok": True,
                "appended": True,
                "index": idx,
                "queue_mode": state_mgr.state.queue_mode,
                "duration": dur,
                "total_duration": state_mgr.state.duration,
                "playlist_count": state_mgr.state.playlist_count,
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

        def _stop(self, q):
            _safe_unlink(PROXY_ERR_FILE)
            _safe_unlink(PROXY_LINK_FILE)
            from ..config import PLAYLIST_FILE
            _safe_unlink(PLAYLIST_FILE)
            _finalize_and_record_previous_attempt(state_mgr.state.url, state_mgr.state.device, wait_s=3.0)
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

        def _next(self, q):
            res = state_mgr.next_track()
            if not res.ok:
                state_mgr.set_last_error(res)
            self._json({
                "ok": res.ok,
                "current_track": state_mgr.state.current_track,
                "title": state_mgr.state.current_track_title,
                "playlist_count": state_mgr.state.playlist_count,
            })

        def _prev(self, q):
            res = state_mgr.prev_track()
            if not res.ok:
                state_mgr.set_last_error(res)
            self._json({
                "ok": res.ok,
                "current_track": state_mgr.state.current_track,
                "title": state_mgr.state.current_track_title,
                "playlist_count": state_mgr.state.playlist_count,
            })

        def _playlist_jump(self, q):
            idx_str = (q.get("index", ["0"])[0]).strip()
            try:
                target_idx = int(idx_str)
            except ValueError:
                target_idx = 0
            if target_idx < 0 or target_idx >= len(state_mgr.playlist.items):
                self._json({"ok": False, "error": "Index out of range"}, 400)
                return
            state_mgr.state.current_track = target_idx
            state_mgr.state.duration = state_mgr.playlist.items[target_idx].duration
            cur_url, cur_title, cur_meta = state_mgr._get_track_target(target_idx)
            state_mgr.state.current_track_title = cur_title

            player = state_mgr.get_player()
            if player:
                from ..drivers.player import DlnaPlayer, CastPlayer
                if isinstance(player, DlnaPlayer):
                    from ..drivers.dlna import set_and_play
                    try:
                        set_and_play(player.driver.control_url, cur_url, cur_title, meta=cur_meta)
                    except Exception as e:
                        log(f"control: playlist jump set_and_play failed: {e}")
                elif isinstance(player, CastPlayer):
                    try:
                        content_type = "video/mp4" if ".mp4" in cur_url else "application/vnd.apple.mpegurl"
                        player.driver.mc.play_media(cur_url, content_type=content_type, title=cur_title)
                    except Exception as e:
                        log(f"control: playlist jump cast play failed: {e}")

            if player and target_idx + 1 < len(state_mgr.playlist.items):
                nxt_url, nxt_title, nxt_meta = state_mgr._get_track_target(target_idx + 1)
                try:
                    player.set_next(nxt_url, nxt_title, meta=nxt_meta)
                except Exception:
                    pass
            save_cast_state(state_mgr.state.to_dict())
            self._json({
                "ok": True,
                "current_track": target_idx,
                "title": cur_title,
                "playlist_count": state_mgr.state.playlist_count,
            })

        def _queue_get(self, q=None):
            from ..servers.media_server import get_queue_items
            items = get_queue_items()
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
            self._json({"ok": True, "count": len(items) if isinstance(items, list) else 0, "mode": mode or "playlist"})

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

        def _stream(self, q):
            raw_url = normalize_media_url((q.get("url", [""])[0] or "").strip())
            if not raw_url:
                self.send_error(400, "Missing url parameter")
                return
            headers_raw = q.get("headers", [""])[0]
            headers = {}
            if headers_raw:
                try:
                    headers = json.loads(headers_raw)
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
                import urllib.parse
                parts = urllib.parse.urlsplit(raw_url)
                host = parts.netloc
                if "astalavr" in host:
                    headers["Referer"] = "https://astalavr.com/"
                    headers["Origin"] = "https://astalavr.com"
                else:
                    headers["Referer"] = f"{parts.scheme}://{host}/"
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

            candidates = []
            if raw_url:
                candidates.append(raw_url)
            medias_param = q.get("medias", [""])[0]
            if medias_param:
                try:
                    m_list = json.loads(medias_param)
                    if isinstance(m_list, list):
                        for u in m_list:
                            u_norm = normalize_media_url(u)
                            if u_norm and u_norm not in candidates:
                                candidates.append(u_norm)
                except Exception:
                    pass

            from ..servers.media_server import get_queue_items
            for it in get_queue_items():
                for u in (it.get("medias") or []):
                    u_norm = normalize_media_url(u)
                    if u_norm and u_norm not in candidates:
                        candidates.append(u_norm)
                if it.get("media"):
                    im_norm = normalize_media_url(it["media"])
                    if im_norm and im_norm not in candidates:
                        candidates.append(im_norm)

            for alt_q in ("1440P", "1080P", "720P", "2048P", "2160P"):
                for base_u in list(candidates):
                    if re.search(r"\b(2048P|2160P|1440P|1080P|720P)\b", base_u, re.I):
                        syn = re.sub(r"\b(2048P|2160P|1440P|1080P|720P)\b", alt_q, base_u, flags=re.I)
                        if syn not in candidates:
                            candidates.append(syn)

            from ..servers.fetch import FetchClient, NullPacer
            client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)
            resp = None
            last_err = "No candidates"
            for cand in candidates:
                try:
                    r = client.fetch(cand, timeout=12.0, range_header=upstream_range)
                    status = r.status_code
                    ct = r.headers.get("Content-Type", "")
                    if status in (200, 206) and not ("text/html" in ct.lower() and not cand.endswith(".html")):
                        resp = r
                        break
                    else:
                        r.close()
                        last_err = f"HTTP {status} {ct}"
                except Exception as e:
                    last_err = str(e)

            if resp is None:
                # Fallback: dynamically fetch parent page HTML to discover ladder sources
                page_url = q.get("page_url", [""])[0]
                if not page_url:
                    from ..servers.media_server import get_queue_items
                    for it in get_queue_items():
                        if it.get("url") and it.get("url").startswith("http"):
                            page_url = it.get("url")
                            break
                if page_url and page_url.startswith("http") and not re.search(r'\.(?:mp4|m3u8|webm)(?:\?|$)', page_url, re.I):
                    discovered = extract_page_media_sources(page_url, default_headers=headers)
                    for cand in discovered:
                        if cand in candidates:
                            continue
                        try:
                            r = client.fetch(cand, timeout=12.0, range_header=upstream_range)
                            status = r.status_code
                            ct = r.headers.get("Content-Type", "")
                            if status in (200, 206) and not ("text/html" in ct.lower() and not cand.endswith(".html")):
                                resp = r
                                break
                            else:
                                r.close()
                                last_err = f"HTTP {status} {ct}"
                        except Exception as e:
                            last_err = str(e)

            if resp is None:
                self.send_error(502, f"Upstream rejected media request: {last_err}")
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

                if range_hdr:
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

                self.send_header("Content-Type", resp.headers.get("Content-Type", "video/mp4"))
                self.send_header("Accept-Ranges", "bytes")
                ao = self._allow_origin()
                self.send_header("Access-Control-Allow-Origin", ao or "*")
                self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Range, X-LanCast-Token, Content-Type")
                self.end_headers()

                if self.command == "HEAD":
                    return

                chunk_size = 65536
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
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
            self._json({"ok": True, "auto_update": get_auto_update_setting()})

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
            from ..servers.media_server import stop_media_server
            stop_media_server()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        log("control: server stopped cleanly")
