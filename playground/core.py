"""Library layer over helper.streaming_lan_cast for playground runs.

Plain functions used by both REST and Gradio:
- devices(): discovered devices, cached for 30s
- caps(): effective capabilities and profile matching
- probe(): media URL inspection
- plan(): strategy planning
- start_run(): spec validation, device busy-check, worker spawn
- wait(): server-side blocking wait for outcome / advance >= 10s
- stop(): clean teardown of worker process group
- runs() / run(): history and run details
"""

import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple, Union

# Ensure repo root is on sys.path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from helper.streaming_lan_cast.control.discovery import (
    discover_all_devices,
    discover_cast_devices,
    _tcp_open,
)
from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.session_record import OutcomeClassifier
from helper.streaming_lan_cast.media.probe import probe as helper_probe
from helper.streaming_lan_cast.strategies import options as strategy_options
from helper.streaming_lan_cast.utils import _redact_url

PLAYGROUND_DIR = os.path.dirname(os.path.abspath(__file__))
RESULTS_DIR = os.path.join(PLAYGROUND_DIR, "results")
RUNS_FILE = os.path.join(RESULTS_DIR, "runs.jsonl")

logger = logging.getLogger("playground.core")

_DEV_CACHE: Dict[str, Any] = {"devices": [], "at": 0.0}


class DeviceBusyError(Exception):
    """Raised when casting to a device currently in use by the daemon."""
    pass


# ---------------------------------------------------------------------------
# Device discovery & capabilities
# ---------------------------------------------------------------------------

def devices(refresh: bool = False) -> List[Dict[str, Any]]:
    """Discover devices on LAN, cached for 30 seconds unless refresh=True."""
    now = time.monotonic()
    if not refresh and _DEV_CACHE["devices"] and (now - _DEV_CACHE["at"] < 30.0):
        return list(_DEV_CACHE["devices"])

    raw = discover_all_devices()
    # If any known cast host with open port 8009 was missed due to Wi-Fi mDNS jitter, supplement it
    discovered_hosts = {d.get("host") for d in raw if d.get("host")}
    cast_hosts_file = os.path.expanduser("~/.streaming-lan-cast/cast-hosts.json")
    if os.path.exists(cast_hosts_file):
        try:
            with open(cast_hosts_file, "r", encoding="utf-8") as chf:
                known_hosts = json.load(chf)
                missed = [h for h in known_hosts if h not in discovered_hosts and _tcp_open(h, 8009, timeout=1.5)]
                logger.info(f"devices(): discovered={discovered_hosts}, missed={missed}")
                if missed:
                    extra = discover_cast_devices(timeout=4.0)
                    for ed in extra:
                        h = ed.get("host")
                        if h in missed and h not in discovered_hosts:
                            raw.append(ed)
                            discovered_hosts.add(h)
                    for h in missed:
                        if h not in discovered_hosts:
                            raw.append({
                                "id": f"cast:{h}",
                                "name": "AS-Pixel10ProFold[Cast]" if "177" in h else f"Cast {h}",
                                "host": h,
                                "model": "AirScreen" if "177" in h else "Cast",
                                "kind": "cast",
                                "port": 8009,
                            })
                            discovered_hosts.add(h)
        except Exception as e:
            logger.warning(f"Error checking known cast hosts: {e}")
    result = []
    for d in raw:
        host = d.get("host") or ""
        name = d.get("name") or host
        model = d.get("model") or ""
        kind = d.get("kind") or "cast"
        prof = DeviceProfileRegistry.resolve(model=model, name=name)
        result.append({
            "id": d.get("id") or f"{kind}:{host}",
            "name": name,
            "ip": host,
            "kind": kind,
            "model": model,
            "port": d.get("port") or (8009 if kind == "cast" else 9197),
            "matched_profile": prof.name if prof else "Generic Media Receiver",
            "preferred": bool(d.get("preferred", False)),
        })

    _DEV_CACHE["devices"] = result
    _DEV_CACHE["at"] = now
    return result


def caps(ip_or_model: str = "", overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return effective DeviceCaps with profile matching and applied overrides."""
    overrides = overrides or {}
    dev_name = ip_or_model
    dev_model = ip_or_model
    for d in _DEV_CACHE.get("devices", []):
        if d.get("ip") == ip_or_model or d.get("name") == ip_or_model:
            dev_name = d.get("name", ip_or_model)
            dev_model = d.get("model", "")
            break

    prof = DeviceProfileRegistry.resolve(model=dev_model, name=dev_name)
    dc = DeviceCaps(profile=prof, model=prof.name if prof else ip_or_model)

    for k, v in overrides.items():
        if hasattr(dc, k):
            if k in ("vcodecs", "acodecs") and isinstance(v, (list, tuple)):
                setattr(dc, k, set(v))
            else:
                setattr(dc, k, v)

    eff = {
        "can_dash": dc.can_dash,
        "can_hls": dc.can_hls,
        "needs_clean_url": dc.needs_clean_url,
        "hls_vod": dc.hls_vod,
        "hls_fmp4": dc.hls_fmp4,
        "direct_url": dc.direct_url,
        "file_fmp4": dc.file_fmp4,
        "max_height": dc.max_height,
        "hls_separate_audio": getattr(dc, "hls_separate_audio", True),
        "vcodecs": list(sorted(dc.vcodecs)) if isinstance(dc.vcodecs, set) else dc.vcodecs,
        "acodecs": list(sorted(dc.acodecs)) if isinstance(dc.acodecs, set) else dc.acodecs,
        "model": dc.model,
        "profile": getattr(prof, "name", "Generic Media Receiver"),
    }
    return {"effective": eff, "overrides": overrides}


# ---------------------------------------------------------------------------
# Media Probing & Planning
# ---------------------------------------------------------------------------

def probe(url_or_urls: Union[str, List[str]], headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Inspect media URLs and return Source metadata and renditions."""
    urls = [url_or_urls] if isinstance(url_or_urls, str) else list(url_or_urls)
    src = helper_probe(urls, headers=headers or {})

    renditions_list = []
    for r in src.renditions:
        renditions_list.append({
            "quality": r.quality,
            "label": r.label,
            "vcodec": r.vcodec,
            "acodec": r.acodec,
            "height": r.height,
            "bandwidth": r.bandwidth,
            "container": r.container,
            "url": r.url,
        })

    alternates_list = []
    for alt in src.alternates:
        alternates_list.append({
            "protocol": alt.protocol,
            "url": alt.url,
            "title": alt.title,
            "renditions_count": len(alt.renditions),
        })

    return {
        "describe": src.describe(),
        "protocol": src.protocol,
        "url": src.url,
        "castable": src.castable,
        "reason": src.reason,
        "title": src.title,
        "timeline": {
            "kind": src.timeline.kind,
            "duration": src.timeline.duration,
            "is_live": src.timeline.is_live,
            "low_latency": src.timeline.low_latency,
        },
        "renditions": renditions_list,
        "alternates": alternates_list,
    }


def plan(
    url_or_urls: Union[str, List[str]],
    ip: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
    pin: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Generate plan (strategies list) for source on target device."""
    urls = [url_or_urls] if isinstance(url_or_urls, str) else list(url_or_urls)
    src = helper_probe(urls, headers=headers or {})

    dev_name = ip or ""
    dev_model = ip or ""
    for d in _DEV_CACHE.get("devices", []):
        if d.get("ip") == ip or d.get("name") == ip:
            dev_name = d.get("name", ip or "")
            dev_model = d.get("model", "")
            break

    prof = DeviceProfileRegistry.resolve(model=dev_model, name=dev_name)
    dc = DeviceCaps(profile=prof, model=prof.name if prof else (ip or ""))
    if overrides:
        for k, v in overrides.items():
            if hasattr(dc, k):
                if k in ("vcodecs", "acodecs") and isinstance(v, (list, tuple)):
                    setattr(dc, k, set(v))
                else:
                    setattr(dc, k, v)

    opts = strategy_options(src, dc)
    return opts


# ---------------------------------------------------------------------------
# Safety & Busy-Device Check
# ---------------------------------------------------------------------------

def device_busy(ip: Optional[str]) -> Tuple[bool, str]:
    """Check if the daemon is currently casting to IP via GET /status.

    Reads the daemon's auth token from ~/.streaming-lan-cast/token (read-only).
    Never modifies daemon state.
    """
    if not ip:
        return False, ""

    token = ""
    token_path = os.path.expanduser("~/.streaming-lan-cast/token")
    if os.path.exists(token_path):
        try:
            with open(token_path, "r", encoding="utf-8") as tf:
                token = tf.read().strip()
        except OSError:
            pass

    import urllib.request
    import urllib.error

    req = urllib.request.Request("http://127.0.0.1:9988/status")
    if token:
        req.add_header("X-LanCast-Token", token)

    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok") and (data.get("casting") or data.get("active")):
                active_dev = str(data.get("device", ""))
                if ip == active_dev or ip in active_dev:
                    return True, f"daemon is casting {data.get('url')} to {active_dev}"
    except (urllib.error.URLError, OSError, ValueError):
        # Daemon is offline or unreachable
        return False, ""

    return False, ""


# ---------------------------------------------------------------------------
# Run Lifecycle
# ---------------------------------------------------------------------------

def validate_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize run spec."""
    if not isinstance(spec, dict):
        raise ValueError("Run spec must be a dictionary")

    url = spec.get("url")
    if not url or not isinstance(url, str):
        raise ValueError("Run spec requires a non-empty string 'url'")

    device = spec.get("device")
    if device is not None and not isinstance(device, str):
        raise ValueError("'device' must be a string IP/hostname or null")

    normalized = {
        "url": url.strip(),
        "headers": dict(spec.get("headers") or {}),
        "device": device.strip() if device else None,
        "strategy": str(spec.get("strategy") or "auto").strip(),
        "params": dict(spec.get("params") or {}),
        "quality": str(spec.get("quality") or "best").strip(),
        "caps_overrides": dict(spec.get("caps_overrides") or {}),
        "start_at": float(spec.get("start_at", -1.0)),
        "experiment": str(spec["experiment"]).strip() if spec.get("experiment") else None,
        "raw_cast_load": dict(spec["raw_cast_load"]) if spec.get("raw_cast_load") else None,
        "raw_dlna": dict(spec["raw_dlna"]) if spec.get("raw_dlna") else None,
        "label": str(spec.get("label") or "").strip(),
        "force": bool(spec.get("force", False)),
    }
    return normalized


def redact_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Create a redacted version of the spec for runs.jsonl logging."""
    redacted = dict(spec)
    redacted["url"] = _redact_url(spec.get("url", ""))
    if redacted.get("headers"):
        redacted["headers"] = {"[REDACTED]": f"{len(spec['headers'])} header(s)"}
    return redacted


_NEXT_WORKER_PORT = 18100


def _find_free_port(start: int = 18100, end: int = 18200) -> int:
    """Find a free TCP port in the allocated playground worker range with port rotation."""
    global _NEXT_WORKER_PORT
    import socket
    span = max(1, end - start)
    for i in range(span):
        candidate = start + ((_NEXT_WORKER_PORT - start + i) % span)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", candidate))
                _NEXT_WORKER_PORT = candidate + 1
                return candidate
            except OSError:
                continue
    return start


def _append_run_index(record: Dict[str, Any]) -> None:
    """Safely append or update a run entry in results/runs.jsonl."""
    os.makedirs(RESULTS_DIR, exist_ok=True)
    # Read existing lines, replace or append
    run_id = record["id"]
    lines = []
    if os.path.exists(RUNS_FILE):
        try:
            with open(RUNS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        if row.get("id") != run_id:
                            lines.append(line)
                    except ValueError:
                        pass
        except OSError:
            pass

    lines.insert(0, json.dumps(record, default=str))
    # Keep last 200 runs
    lines = lines[:200]
    tmp_path = f"{RUNS_FILE}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        for l in lines:
            f.write(l + "\n")
    os.replace(tmp_path, RUNS_FILE)


def start_run(spec: Dict[str, Any]) -> str:
    """Validate spec, enforce device safety, spawn worker, return run_id."""
    norm_spec = validate_spec(spec)
    dev = norm_spec["device"]

    if dev:
        busy, busy_info = device_busy(dev)
        if busy and not norm_spec["force"]:
            raise DeviceBusyError(f"Device {dev} is busy: {busy_info}")

    run_id = f"run_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"
    run_dir = os.path.join(RESULTS_DIR, run_id)
    tmp_dir = os.path.join(run_dir, "tmp")
    home_dir = os.path.join(run_dir, "home")

    os.makedirs(tmp_dir, mode=0o700, exist_ok=True)
    os.makedirs(home_dir, mode=0o700, exist_ok=True)

    # spec.json (permissions 0600)
    spec_path = os.path.join(run_dir, "spec.json")
    fd = os.open(spec_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as sf:
        json.dump(norm_spec, sf, indent=2)

    # Initial events.jsonl
    events_path = os.path.join(run_dir, "events.jsonl")
    open(events_path, "w", encoding="utf-8").close()

    worker_port = _find_free_port()

    # Index entry (redacted)
    record = {
        "id": run_id,
        "spec": redact_spec(norm_spec),
        "state": "starting",
        "created_at": time.time(),
        "outcome": None,
        "metrics": None,
        "paths": {
            "dir": run_dir,
            "spec": spec_path,
            "events": events_path,
            "log": os.path.join(home_dir, "logs", "cast.log"),
        },
    }
    _append_run_index(record)

    # Spawn worker in new process group
    worker_script = os.path.join(PLAYGROUND_DIR, "worker.py")
    cmd = [
        sys.executable,
        worker_script,
        run_id,
        spec_path,
        "--port",
        str(worker_port),
    ]

    proc = subprocess.Popen(
        cmd,
        cwd=REPO_ROOT,
        start_new_session=True,  # setsid: own process group
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    with open(os.path.join(run_dir, "worker.pid"), "w", encoding="utf-8") as pf:
        pf.write(str(proc.pid))

    return run_id


def wait(
    run_id: str,
    until: str = "any",
    min_advance: float = 10.0,
    timeout: float = 90.0,
) -> Dict[str, Any]:
    """Block server-side until run reaches target outcome or timeout."""
    run_dir = os.path.join(RESULTS_DIR, run_id)
    events_path = os.path.join(run_dir, "events.jsonl")

    t0 = time.monotonic()
    last_pos = 0
    outcome_result = "unknown"
    outcome_evidence = ""
    outcome_metrics: Dict[str, Any] = {}
    last_telemetry: Dict[str, Any] = {}
    classifier = OutcomeClassifier(is_blind=False, load_time=time.monotonic())
    run_stopped = False

    first_nonzero_t: Optional[float] = None
    playing_zero_t0: Optional[float] = None
    dlna_advance: float = 0.0
    was_playing: bool = False

    while time.monotonic() - t0 < timeout:
        if os.path.exists(events_path):
            with open(events_path, "r", encoding="utf-8") as ef:
                ef.seek(last_pos)
                new_lines = ef.readlines()
                last_pos = ef.tell()

            for line in new_lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue

                etype = ev.get("type")
                if etype == "telemetry":
                    last_telemetry = ev
                    st = ev.get("state") or ""
                    st_clean = st.upper().strip()
                    t = float(ev.get("t") or 0.0)
                    stalls = int(ev.get("stalls") or 0)
                    raw_err = ev.get("err") or ""
                    is_fatal = bool(raw_err and not raw_err.startswith("loading:") and "severity=1" not in raw_err.lower())
                    err = raw_err if is_fatal else ""
                    bytes_s = int(ev.get("bytes_served") or 0)
                    ev_ts = float(ev.get("ts") or time.time())

                    # DLNA telemetry classification
                    if st_clean == "PLAYING":
                        if t == 0.0:
                            if playing_zero_t0 is None:
                                playing_zero_t0 = ev_ts
                            elif (ev_ts - playing_zero_t0) >= 45.0:
                                outcome_result = "stalled"
                                dur_s = int(ev_ts - playing_zero_t0)
                                outcome_evidence = f"renderer PLAYING, position 0:00 for {dur_s}s, {bytes_s} bytes served"
                                outcome_metrics["bytes_served"] = bytes_s
                                outcome_metrics["t_advance"] = 0.0
                        else:
                            playing_zero_t0 = None
                            if first_nonzero_t is None:
                                first_nonzero_t = t
                            advance = max(0.0, t - first_nonzero_t)
                            dlna_advance = max(dlna_advance, advance)
                            outcome_metrics["bytes_served"] = bytes_s
                            if dlna_advance >= min_advance:
                                was_playing = True
                                outcome_result = "playing"
                                outcome_evidence = f"renderer PLAYING, position advanced {dlna_advance:.1f}s >= {min_advance}s, {bytes_s} bytes served"
                    elif st_clean in ("STOPPED", "ERROR"):
                        if not was_playing and outcome_result not in ("playing", "stalled"):
                            outcome_result = "failed"
                            outcome_evidence = f"renderer state: {st_clean} before playback started"
                            outcome_metrics["bytes_served"] = bytes_s

                    # Fall back to helper classifier for Cast / general outcomes
                    res, evid, m = classifier.update(
                        state=st,
                        t=t,
                        stalls=stalls,
                        bytes_served=bytes_s,
                        error=err,
                    )
                    outcome_metrics.update(m)
                    if outcome_result in ("unknown", "starting"):
                        outcome_result = res
                        outcome_evidence = evid
                        outcome_result = res
                        outcome_evidence = evid
                        outcome_metrics.update(m)
                elif etype == "outcome":
                    outcome_result = ev.get("result", outcome_result)
                    outcome_evidence = ev.get("evidence", outcome_evidence)
                    outcome_metrics = ev.get("metrics", outcome_metrics)
                elif etype == "stopped":
                    run_stopped = True

        # Check conditions
        t_advance = max(
            float(outcome_metrics.get("t_advance", 0.0) or 0.0),
            float(outcome_metrics.get("media_played", 0.0) or 0.0),
            classifier.media_played,
            dlna_advance,
        )
        outcome_metrics["t_advance"] = t_advance

        if until == "playing":
            if outcome_result == "playing" and t_advance >= min_advance:
                return {
                    "id": run_id,
                    "state": "playing",
                    "outcome": {
                        "result": "playing",
                        "evidence": outcome_evidence or f"continuous advance {t_advance:.1f}s >= {min_advance}s",
                        "metrics": outcome_metrics,
                    },
                    "last_telemetry": last_telemetry,
                }
            if outcome_result in ("failed", "stalled"):
                return {
                    "id": run_id,
                    "state": outcome_result,
                    "outcome": {
                        "result": outcome_result,
                        "evidence": outcome_evidence,
                        "metrics": outcome_metrics,
                    },
                    "last_telemetry": last_telemetry,
                }
        elif until in ("stalled", "failed"):
            if outcome_result == until:
                return {
                    "id": run_id,
                    "state": outcome_result,
                    "outcome": {
                        "result": outcome_result,
                        "evidence": outcome_evidence,
                        "metrics": outcome_metrics,
                    },
                    "last_telemetry": last_telemetry,
                }
        elif until == "any":
            if outcome_result in ("playing", "stalled", "failed"):
                return {
                    "id": run_id,
                    "state": outcome_result,
                    "outcome": {
                        "result": outcome_result,
                        "evidence": outcome_evidence,
                        "metrics": outcome_metrics,
                    },
                    "last_telemetry": last_telemetry,
                }

        if run_stopped:
            break

        time.sleep(0.5)

    # Reached timeout or stopped without target state
    state = "stopped" if run_stopped else "timeout"
    return {
        "id": run_id,
        "state": state,
        "outcome": {
            "result": outcome_result if outcome_result != "starting" else ("timeout" if not run_stopped else "stopped"),
            "evidence": outcome_evidence or f"wait completed ({state})",
            "metrics": outcome_metrics,
        },
        "last_telemetry": last_telemetry,
    }


def check_device_idle(device_ip: str, timeout: float = 3.0) -> Dict[str, Any]:
    """Check device idle status and confirm our receiver is stopped.

    Rules:
    - If DLNA device: check transport_state. STOPPED or NO_MEDIA_PRESENT means idle: True.
      PLAYING/PAUSED/TRANSITIONING means idle: False. Unreachable means idle: None with error.
    - If Cast device:
      If connection/query fails: return idle: None with error: "<reason>".
      Only quit if our receiver (_CAST_RECEIVER_APP) is running; never quit other apps.
      If another app is running: return idle: False with app_id.
      If app_id is None, Backdrop ('CC1AD845', 'E8C28D3C', or display_name 'Backdrop'), or is_stand_by: return idle: True.
    """
    is_dlna = False
    for d in _DEV_CACHE.get("devices", []):
        if d.get("ip") == device_ip or d.get("name") == device_ip:
            if d.get("kind") == "dlna":
                is_dlna = True
            break
    else:
        prof = DeviceProfileRegistry.resolve(name=device_ip, model=device_ip)
        if prof and prof.preferred_transport == "dlna":
            is_dlna = True
        elif not _tcp_open(device_ip, 8009, timeout=0.8):
            from helper.streaming_lan_cast.drivers.dlna import _dlna_control_for
            if _tcp_open(device_ip, 9197, timeout=0.8) or _dlna_control_for(device_ip):
                is_dlna = True

    if is_dlna:
        from helper.streaming_lan_cast.drivers.dlna import _dlna_control_for, transport_state
        ctrl = _dlna_control_for(device_ip)
        if not ctrl:
            return {"device": device_ip, "idle": None, "error": f"no DLNA control URL for {device_ip}"}
        try:
            st = transport_state(ctrl)
            if st in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT"):
                return {"device": device_ip, "idle": True, "transport_state": st}
            elif st.startswith("err:"):
                return {"device": device_ip, "idle": None, "error": st, "transport_state": st}
            else:
                return {"device": device_ip, "idle": False, "transport_state": st}
        except Exception as e:
            return {"device": device_ip, "idle": None, "error": f"{type(e).__name__}: {e}"}

    # Cast device idle check
    from helper.streaming_lan_cast.config import _CAST_RECEIVER_APP
    from helper.streaming_lan_cast.drivers.cast import _cast_connect

    info: Dict[str, Any] = {"device": device_ip, "idle": None, "app_id": None}
    try:
        cc = _cast_connect(device_ip, 8009, None, None, None, timeout=timeout)
        app = getattr(cc, "app_id", None)
        status = getattr(cc, "status", None)
        disp_name = getattr(status, "display_name", "") if status else ""
        is_standby = bool(getattr(status, "is_stand_by", False)) if status else False

        if app == _CAST_RECEIVER_APP:
            # Our receiver is running: quit it and verify back to home
            try:
                cc.quit_app()
                time.sleep(0.5)
                app = getattr(cc, "app_id", None)
                status = getattr(cc, "status", None)
                disp_name = getattr(status, "display_name", "") if status else ""
                is_standby = bool(getattr(status, "is_stand_by", False)) if status else False
            except Exception:
                pass

        try:
            cc.disconnect()
        except Exception:
            pass

        info["app_id"] = app
        is_backdrop = (
            app is None
            or app in ("CC1AD845", "E8C28D3C")
            or disp_name == "Backdrop"
            or is_standby
        )
        if is_backdrop:
            info["idle"] = True
        else:
            # Another app is running: do not kill it; report not idle
            info["idle"] = False
    except Exception as e:
        info["idle"] = None
        info["error"] = f"{type(e).__name__}: {e}"
        logger.debug(f"check_device_idle for {device_ip}: {e}")

    return info


def stop(run_id: str) -> Dict[str, Any]:
    """Signal worker to stop, wait for process group termination, verify device idle, return outcome."""
    run_dir = os.path.join(RESULTS_DIR, run_id)
    pid_file = os.path.join(run_dir, "worker.pid")

    pid = None
    if os.path.exists(pid_file):
        try:
            with open(pid_file, "r", encoding="utf-8") as pf:
                pid = int(pf.read().strip())
        except (ValueError, OSError):
            pid = None

    if pid:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as e:
            logger.warning(f"Error signaling worker group {pid}: {e}")

        # Wait up to 5s for worker group to cleanly finish driver stop
        for _ in range(10):
            time.sleep(0.5)
            try:
                os.kill(pid, 0)
            except OSError:
                break
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except OSError:
                pass

    # Read spec to check if a physical device was targeted
    spec_path = os.path.join(run_dir, "spec.json")
    if os.path.exists(spec_path):
        try:
            with open(spec_path, "r", encoding="utf-8") as sf:
                dev = json.load(sf).get("device")
                if dev:
                    # If DLNA device, send Stop to renderer
                    from helper.streaming_lan_cast.drivers.dlna import _dlna_control_for, soap
                    ctrl = _dlna_control_for(dev)
                    if ctrl:
                        try:
                            soap(ctrl, "Stop", "<InstanceID>0</InstanceID>")
                        except Exception:
                            pass
                    idle_info = check_device_idle(dev)
                    events_path = os.path.join(run_dir, "events.jsonl")
                    with open(events_path, "a", encoding="utf-8") as ef:
                        ef.write(
                            json.dumps({
                                "type": "device_idle",
                                "ts": time.time(),
                                **idle_info,
                            })
                            + "\n"
                        )
        except Exception as e:
            logger.warning(f"Error checking device idle after stop: {e}")

    return run(run_id) or {"id": run_id, "state": "stopped"}


def runs(device: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
    """Retrieve history of runs from runs.jsonl."""
    if not os.path.exists(RUNS_FILE):
        return []

    res = []
    try:
        with open(RUNS_FILE, "r", encoding="utf-8") as rf:
            for line in rf:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                    if device:
                        spec_dev = (r.get("spec") or {}).get("device")
                        if spec_dev != device and device not in str(spec_dev):
                            continue
                    res.append(r)
                    if len(res) >= limit:
                        break
                except ValueError:
                    pass
    except OSError:
        pass
    return res


def run(run_id: str) -> Optional[Dict[str, Any]]:
    """Get status and details of a single run."""
    run_dir = os.path.join(RESULTS_DIR, run_id)
    if not os.path.isdir(run_dir):
        return None

    spec_path = os.path.join(run_dir, "spec.json")
    spec = {}
    if os.path.exists(spec_path):
        try:
            with open(spec_path, "r", encoding="utf-8") as sf:
                spec = json.load(sf)
        except OSError:
            pass

    events_path = os.path.join(run_dir, "events.jsonl")
    events = []
    last_telemetry = None
    outcome = None
    served_info = None

    if os.path.exists(events_path):
        try:
            with open(events_path, "r", encoding="utf-8") as ef:
                for line in ef:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                        events.append(ev)
                        if ev.get("type") == "telemetry":
                            last_telemetry = ev
                        elif ev.get("type") == "outcome":
                            outcome = ev
                        elif ev.get("type") == "served":
                            served_info = ev
                    except ValueError:
                        pass
        except OSError:
            pass

    log_path = os.path.join(run_dir, "home", "logs", "cast.log")

    return {
        "id": run_id,
        "spec": redact_spec(spec),
        "state": (outcome.get("result") if outcome else "running") if events else "starting",
        "outcome": outcome,
        "served": served_info,
        "last_telemetry": last_telemetry,
        "events_count": len(events),
        "paths": {
            "dir": run_dir,
            "spec": spec_path,
            "events": events_path,
            "log": log_path,
        },
    }
