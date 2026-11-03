"""Control server daemon handling HTTP requests from the browser extension."""

import html
import http.server
import json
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
from typing import Any, Dict, List, Optional

from ..config import (
    CAST_LOG,
    DAEMON_LOG,
    HELPER_VERSION,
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
    _H264_MAXH,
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
from ..drivers.cast import cast_quit
from ..drivers.dlna import _dlna_control_for
from ..drivers.player import NullPlayer, create_player
from ..servers import (
    ThreadingHTTPServer,
    _classify_stream,
    _page_hls_ladder,
    _prefer_h264_codec,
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
    secure_token_file,
)
from .discovery import _refresh_devices, cached_devices, peek_device_by_host
from .launcher import (
    build_cast_args,
    launch_proxy,
    launch_stop,
    spawn_proxy,
)
from .qualities import (
    fetch_stream_title,
    resolve_qualities,
    resolve_recording,
    stream_meta,
)
from .state import CastStateManager

_SHUTDOWN_EVENT = threading.Event()


def _check_latest_version() -> None:
    """Best-effort background check of the published version manifest."""
    try:
        req = urllib.request.Request(
            VERSION_URL,
            headers={"User-Agent": f"streaming-lan-cast/{HELPER_VERSION}"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read(4096).decode("utf-8", "replace"))
        latest = str(data.get("helper", "")).strip()
        if re.match(r"^\d+\.\d+", latest):
            _UPDATE["latest"] = latest
            _UPDATE["min_ext"] = str(data.get("min_extension", "") or "").strip()
    except Exception:
        pass


def _update_check_loop(shutdown_event: Optional[threading.Event] = None) -> None:
    event = shutdown_event or _SHUTDOWN_EVENT
    while not event.is_set():
        _check_latest_version()
        if event.wait(timeout=6 * 3600):
            break


def _refresh_ytdlp() -> None:
    """Upgrade pip-managed yt-dlp at most once a week on standard Python environments."""
    if getattr(sys, "frozen", False) or not _ytdlp_cmd():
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


def serve_control(port: int, entrypoint: Optional[str] = None) -> None:
    """Start localhost HTTP control server daemon for the browser extension."""
    _SHUTDOWN_EVENT.clear()
    AppLifecycle.bootstrap(process_type="daemon", require_token=True)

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
        )
        state_mgr.set_grace(10.0)
        log(f"recovered cast state: {state_mgr.state.name or state_mgr.state.device} <- {state_mgr.state.url}")
    else:
        clear_cast_state()

    def relaunch_current(u, d, qy, media, headers, kind="dlna", cast=None, title=""):
        extra = build_cast_args(
            url=u,
            device=d,
            quality=qy,
            media=media,
            kind=kind,
            cast_info=cast,
            title=title,
            headers=headers,
            awake=True,
            meta=True,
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
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            return True

        def do_GET(self):
            try:
                if not self._host_ok() or not self._authed():
                    return
                u = urllib.parse.urlparse(self.path)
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
                    "/logs/tail": self._logs_tail,
                    "/logs/config": self._logs_config_get,
                    "/profiles": self._profiles,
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
                try:
                    length = int(self.headers.get("Content-Length", 0) or 0)
                except ValueError:
                    length = 0
                if length > 262144:
                    self._json({"ok": False, "error": "request too large"}, 413)
                    return
                body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
                q = urllib.parse.parse_qs(body)
                if u.path == "/cast":
                    self._cast(q)
                elif u.path == "/qualities":
                    self._qualities(q)
                elif u.path == "/recording":
                    self._recording(q)
                elif u.path == "/play":
                    self._play(q)
                elif u.path == "/pause":
                    self._pause(q)
                elif u.path == "/seek":
                    self._seek(q)
                elif u.path == "/logs/config":
                    self._logs_config(body)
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

        def _devices(self, q):
            self._json({"ok": True, "devices": cached_devices()})

        def _qualities(self, q):
            qurl = (q.get("url", [""])[0]).strip()
            raw_h = (q.get("h", [""])[0]).strip()
            raw_urls = (q.get("urls", [""])[0]).strip()
            raw_lad = (q.get("ladder", [""])[0]).strip()
            ldiag = (q.get("ldiag", [""])[0]).strip()
            res = resolve_qualities(qurl=qurl, raw_h=raw_h, raw_urls=raw_urls, raw_lad=raw_lad, ldiag=ldiag)
            self._json(res)

        def _recording(self, q):
            urls_raw = (q.get("urls", [""])[0]).strip()
            page = (q.get("page", [""])[0]).strip()
            quality = q.get("quality", ["best"])[0]
            raw_h = (q.get("h", [""])[0]).strip()
            res = resolve_recording(urls_raw=urls_raw, page=page, quality=quality, raw_h=raw_h, rec_cache=state_mgr.rec_cache)
            self._json(res)

        def _cast(self, q):
            url = (q.get("url", [""])[0]).strip()
            device = (q.get("device", [""])[0]).strip()
            name = (q.get("name", [""])[0]).strip()
            title = (q.get("title", [""])[0]).strip()
            quality = _safe_quality(q.get("quality", [""])[0])
            media = (q.get("media", [""])[0]).strip()
            medias_raw = (q.get("medias", [""])[0]).strip()
            headers = parse_replay_headers(q.get("headers", [""])[0])
            medias = []
            src_kind, src_vod, src_ll = "", False, False

            if media and not (media.startswith("http://") or media.startswith("https://")):
                media = ""

            if not (url.startswith("http://") or url.startswith("https://") or media):
                self._json({"ok": False, "error": "invalid URL: " + url[:60]})
                return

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
                try:
                    medias = json.loads(medias_raw) if medias_raw else []
                except Exception:
                    medias = []
                medias = [m for m in medias if isinstance(m, str)] if isinstance(medias, list) else []
                hmap = _headers_list_to_map(headers)
                model = None
                if picked_url:
                    cand = _classify_stream([picked_url], hmap, probe_media=False)
                    if cand["source"] and cand["castable"]:
                        model = cand
                        log(f"control: quality {quality} -> its own stream")
                if model is None and medias:
                    model = _classify_stream(medias, hmap)
                if model is not None:
                    if not model.get("source") or not model.get("castable"):
                        reason = model.get("reason") or "unplayable"
                        log(f"control: cast rejected ({reason}) {_redact_url(model.get('source', ''))[:70]}")
                        _emsg = {
                            "obfuscated": "this server hides the video inside images - try another server",
                            "drm": "this stream is DRM-protected",
                        }
                        self._json({"ok": False, "reason": reason, "error": _emsg.get(reason, f"stream not castable ({reason})")})
                        return

                    target = model["source"]
                    vs = model.get("variants") or []
                    pick = next((v for v in vs if v.get("quality") == quality), None) or (vs[0] if vs else None)
                    if pick and pick.get("url"):
                        target = pick["url"]

                    _lad = _page_hls_ladder(q.get("ladder", [""])[0], target)
                    if _lad:
                        ladder_pick = _prefer_h264_codec(_lad, _safe_quality(quality))
                        if ladder_pick.get("url"):
                            if ladder_pick.get("height", 0) > _H264_MAXH:
                                log(f"control: rendition too tall for the decoder -> {ladder_pick.get('height', 0)}p")
                            else:
                                target = ladder_pick["url"]
                                quality = f"{ladder_pick['height']}p"
                    elif pick and pick.get("height", 0) > _H264_MAXH and pick.get("vcodec", "") in ("h264", ""):
                        log(f"control: rendition too tall for the decoder -> {pick.get('height', 0)}p")

                    if model.get("live") and model.get("source"):
                        target = model["source"]

                    src_kind = str(model.get("kind") or "hls")
                    src_vod = bool(model.get("vod", not model.get("live", True)))
                    src_ll = bool(model.get("ll", model.get("low_latency", False)))
                    media = target

            if not media and url:
                probe = probe_stream(url, headers=headers)
                if probe.get("status") == "drm" or probe.reason == "drm":
                    self._json({"ok": False, "reason": "drm", "error": "this stream is DRM-protected and cannot be cast"})
                    return

            cast_info = peek_device_by_host(device) if device else None
            is_cast = bool(cast_info and cast_info.get("kind") == "cast")
            kind_proto = TransportProtocol.CAST if is_cast else TransportProtocol.DLNA

            _dvr_back, _dvr_win = 0.0, 0.0
            try:
                _dvr_back = max(0.0, float(q.get("dvr_back", ["0"])[0] or 0))
            except (ValueError, TypeError):
                pass
            try:
                _dvr_win = max(0.0, float(q.get("dvr_window", ["0"])[0] or 0))
            except (ValueError, TypeError):
                pass

            dev_name = name or (cast_info.get("name") if cast_info else "") or device
            dev_model = (cast_info.get("model") if cast_info else "") or ""
            explicit_profile = (q.get("profile", [""])[0]).strip()
            if explicit_profile and explicit_profile.lower() != "auto":
                target_profile = DeviceProfileRegistry.get(explicit_profile)
            else:
                target_profile = DeviceProfileRegistry.resolve(model=dev_model, name=dev_name)

            force_hls = (q.get("force_hls", ["0"])[0]).strip().lower() in ("1", "true", "yes")

            extra = build_cast_args(
                url=url,
                device=device,
                quality=quality,
                media=media,
                kind=kind_proto.value,
                cast_info=cast_info,
                title=title or url,
                headers=headers,
                dvr_back=_dvr_back,
                dvr_window=_dvr_win,
                src_kind=src_kind,
                src_vod=src_vod,
                src_ll=src_ll,
                awake=True,
                meta=True,
                profile=target_profile.name if target_profile != DeviceProfileRegistry._DEFAULT else "",
                force_hls=force_hls,
            )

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
                headers={h.split(":", 1)[0].strip(): h.split(":", 1)[1].strip() for h in headers if ":" in h},
            )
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

            state_mgr.set_grace(12.0)
            epoch = state_mgr.bump_epoch()

            spawn_proxy(extra, headers=headers, self_script=self_script)
            log(f"control: cast {_redact_url(url)} -> {name or device or 'default'}")

            # Background thread to resolve title if missing
            if not title and url:
                def _title_worker(target_url, cur_epoch):
                    t = fetch_stream_title(target_url)
                    if t:
                        state_mgr.update_title(t, cur_epoch)
                threading.Thread(target=_title_worker, args=(url, epoch), daemon=True).start()

            self._json({"ok": True, "casting": True})

        def _quality(self, q):
            val = _safe_quality(q.get("value", [""])[0])
            alive, snap = state_mgr.get_snap()
            if not state_mgr.state.url:
                self._json({"ok": True, "quality": val, "casting": False})
                return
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
                [f"{k}: {v}" for k, v in state_mgr.state.headers.items()],
                state_mgr.state.kind.value,
                {
                    "uuid": state_mgr.state.cast_uuid,
                    "port": state_mgr.state.cast_port,
                    "model": state_mgr.state.cast_model,
                    "name": state_mgr.state.cast_name,
                },
                state_mgr.state.title,
            )
            self._json({"ok": True, "quality": val, "casting": True})

        def _stop(self, q):
            _safe_unlink(PROXY_ERR_FILE)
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

        def _seek(self, q):
            raw_pos = (q.get("pos", [""])[0] or q.get("at", ["0"])[0]).strip()
            try:
                pos = float(raw_pos)
            except (ValueError, TypeError):
                pos = 0.0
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
            req = {}
            if (q.get("live", [""])[0]).strip():
                req = {"live": True}
            elif (q.get("at", [""])[0]).strip():
                try:
                    req = {"at": float(q["at"][0])}
                except ValueError:
                    pass
            if not req:
                self._json({"ok": False, "error": "missing rewind target"})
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
            perror = None
            try:
                with open(PROXY_ERR_FILE, encoding="utf-8") as ef:
                    pe = json.load(ef)
                if time.time() - pe.get("ts", 0) < 90:
                    perror = pe.get("code", 410)
            except Exception:
                pass

            _nolive = os.path.exists(PROXY_NOLIVE_FILE)
            _seekable = ""
            try:
                with open(PROXY_SEEK_FILE, encoding="utf-8") as _sf:
                    _seekable = (_sf.read(16) or "vod").strip()
            except OSError:
                _seekable = ""

            _dvr_on = bool(alive and state_mgr.dvr_urls)
            if _dvr_on and not state_mgr.dvr_told:
                state_mgr.dvr_told = True
                log("control: offering rewind to the popup (recording resolved)")

            resp = {"ok": True, "casting": alive, "active": alive, **snap}
            if perror:
                resp["perror"] = perror
            if _nolive and alive:
                resp["nolive"] = True
            if _seekable and alive:
                resp["seekable"] = _seekable
            if _dvr_on:
                resp["dvr"] = True

            player = state_mgr.get_player()
            resp["capabilities"] = sorted([
                c.value if hasattr(c, "value") else str(c)
                for c in player.capabilities
            ])
            last_err = state_mgr.get_last_error()
            if last_err:
                resp["last_error"] = last_err.to_dict()

            self._json(resp)

        def _ping(self, q):
            pg = (q.get("pg", [""])[0]).strip()
            if pg and pg != _PAGE_NOTE.get("last"):
                _PAGE_NOTE["last"] = pg
                log(f"control: page reports live/behind/window {pg[:90]}")
            resp = {"ok": True, "pong": True, "version": HELPER_VERSION}
            if _UPDATE.get("latest"):
                resp["latest"] = _UPDATE["latest"]
                if _UPDATE.get("min_ext"):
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

        def _logs_config_get(self, q):
            self._json({"ok": True, "level": LogManager.get_level()})

        def _profiles(self, q):
            self._json({"ok": True, "profiles": DeviceProfileRegistry.list_profiles()})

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

    threading.Thread(target=_dev_loop, daemon=True).start()
    threading.Thread(target=_update_check_loop, daemon=True).start()
    threading.Thread(target=_refresh_ytdlp_loop, daemon=True).start()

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
            server.server_close()
        except Exception:
            pass
        log("control: server stopped cleanly")
