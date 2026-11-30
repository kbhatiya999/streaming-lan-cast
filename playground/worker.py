"""Playground per-cast worker process.

Spawns as its own process group per run.
Sets SLC_HOME and TMPDIR *before* importing any helper code.
Imports and calls cast_session and run_player_session directly (drift guard).
"""

import argparse
import atexit
import json
import os
import signal
import sys
import threading
import time

# ---------------------------------------------------------------------------
# CRITICAL: Configure isolation environment BEFORE importing helper modules!
# ---------------------------------------------------------------------------

if len(sys.argv) < 3:
    sys.stderr.write("Usage: worker.py <run_id> <spec_path> [--port PORT]\n")
    sys.exit(1)

RUN_ID = sys.argv[1]
SPEC_PATH = sys.argv[2]

ap = argparse.ArgumentParser()
ap.add_argument("run_id")
ap.add_argument("spec_path")
ap.add_argument("--port", type=int, default=18100)
cli_args, _ = ap.parse_known_args()

WORKER_PORT = cli_args.port
RUN_DIR = os.path.dirname(os.path.abspath(SPEC_PATH))
HOME_DIR = os.path.join(RUN_DIR, "home")
TMP_DIR = os.path.join(RUN_DIR, "tmp")

os.environ["SLC_HOME"] = os.path.abspath(HOME_DIR)
os.environ["TMPDIR"] = os.path.abspath(TMP_DIR)
os.environ["SLC_PORT"] = str(WORKER_PORT)

import tempfile
tempfile.tempdir = os.path.abspath(TMP_DIR)

# Ensure repo root is on sys.path
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# ---------------------------------------------------------------------------
# Now import helper modules
# ---------------------------------------------------------------------------

from helper.streaming_lan_cast.cli import run_player_session
from helper.streaming_lan_cast.config import _PROXY_STATS
from helper.streaming_lan_cast.core.lifecycle import AppLifecycle
from helper.streaming_lan_cast.core.orchestrator import cast_session
from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry
from helper.streaming_lan_cast.core.session import DeviceCaps, MediaSession
from helper.streaming_lan_cast.core.session_record import OutcomeClassifier, read_session
from helper.streaming_lan_cast.drivers.cast import CastDriver
from helper.streaming_lan_cast.drivers.dlna import (
    DlnaDriver,
    _dlna_control_for,
    _parse_time_str,
    didl_vod,
    position_info,
    soap,
    transport_state,
)
from helper.streaming_lan_cast.utils import lan_ip

EVENTS_FILE = os.path.join(RUN_DIR, "events.jsonl")
_EVENTS_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_DRIVER = None
_SESSION = None


def emit_event(ev_type: str, **kwargs) -> None:
    """Append a structured JSON event line to events.jsonl."""
    payload = {"type": ev_type, "ts": time.time(), **kwargs}
    with _EVENTS_LOCK:
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, default=str) + "\n")
            f.flush()


def _sig_handler(signum, frame):
    _STOP_EVENT.set()
    if _DRIVER and hasattr(_DRIVER, "stop"):
        try:
            _DRIVER.stop()
        except Exception:
            pass
    if _SESSION and hasattr(_SESSION, "cleanup"):
        try:
            _SESSION.cleanup()
        except Exception:
            pass
    emit_event("stopped", reason=f"signal_{signum}")
    sys.exit(0)


def _at_exit_cleanup():
    if _DRIVER and hasattr(_DRIVER, "stop"):
        try:
            _DRIVER.stop()
        except Exception:
            pass
    if _SESSION and hasattr(_SESSION, "cleanup"):
        try:
            _SESSION.cleanup()
        except Exception:
            pass


atexit.register(_at_exit_cleanup)
signal.signal(signal.SIGTERM, _sig_handler)
signal.signal(signal.SIGINT, _sig_handler)


def main():
    with open(SPEC_PATH, "r", encoding="utf-8") as sf:
        spec = json.load(sf)

    # 1. Bootstrap helper lifecycle inside the isolated SLC_HOME
    AppLifecycle.bootstrap(process_type="cast")

    # Load experiment if specified (Gate 1.5 §1c)
    experiment = spec.get("experiment")
    if experiment:
        import importlib
        try:
            exp_mod = importlib.import_module(f"playground.experiments.{experiment.replace('-', '_')}")
            if hasattr(exp_mod, "register"):
                from helper.streaming_lan_cast.strategies import REGISTRY
                exp_mod.register(REGISTRY)
        except Exception as e:
            sys.stderr.write(f"Failed to load experiment {experiment}: {e}\n")

    url = spec.get("url") or ""
    device = spec.get("device")
    strategy = spec.get("strategy") or ""
    if strategy == "auto":
        strategy = ""
    params = spec.get("params") or {}
    quality = spec.get("quality") or "best"
    caps_overrides = spec.get("caps_overrides") or {}
    start_at = float(spec.get("start_at", -1.0))
    headers = spec.get("headers") or {}

    # 2. Setup DeviceCaps and resolve transport (Gate 1.5 §1a)
    dev_name = device or ""
    dev_model = ""
    dev_kind = "cast"
    if device:
        try:
            from playground.core import devices as get_devices
            for d in get_devices():
                if d.get("ip") == device or d.get("name") == device:
                    dev_name = d.get("name", device)
                    dev_model = d.get("model", "")
                    dev_kind = d.get("kind", "cast")
                    break
        except Exception:
            pass
        prof = DeviceProfileRegistry.resolve(name=dev_name, model=dev_model)
        if prof and prof.preferred_transport == "dlna":
            dev_kind = "dlna"
        elif _dlna_control_for(device, ""):
            dev_kind = "dlna"
        caps = DeviceCaps(profile=prof, model=prof.name if prof else dev_name, transport=dev_kind)
    elif spec.get("raw_dlna"):
        caps = DeviceCaps(transport="dlna", model="Headless DLNA")
        dev_kind = "dlna"
    else:
        # Headless mode: universal receiver capabilities
        is_dlna_exp = (strategy == "x-hls-to-ts" or experiment == "x-hls-to-ts")
        caps = DeviceCaps(
            can_dash=True,
            can_hls=True,
            direct_url=True,
            file_fmp4=True,
            hls_fmp4=True,
            transport="dlna" if is_dlna_exp else "cast",
            model="Headless Harness",
        )
        if is_dlna_exp:
            dev_kind = "dlna"

    # Apply capability overrides
    for k, v in caps_overrides.items():
        if hasattr(caps, k):
            if k in ("vcodecs", "acodecs") and isinstance(v, (list, tuple)):
                setattr(caps, k, set(v))
            else:
                setattr(caps, k, v)

    # 3. Build cast CLI args
    is_direct = any(url.lower().split("?")[0].endswith(ext) for ext in (".m3u8", ".mpd", ".mp4", ".ts", ".webm"))
    args = argparse.Namespace(
        url="" if is_direct else url,
        media_url=url if is_direct else "",
        tv=device or "127.0.0.1",
        quality=quality,
        strategy=strategy,
        params=json.dumps(params) if params else "",
        add_header=[f"{k}={v}" for k, v in headers.items()],
        start_at=start_at,
        dvr_start=start_at,
        cast=(caps.transport == "cast"),
        cast_port=8009,
        cast_uuid="",
        cast_model=dev_model or getattr(caps, "model", "") or "",
        cast_name=dev_name or device or "Headless",
        managed=True,
        no_awake=True,
        insecure=False,
        port=WORKER_PORT,
        live_edge=2,
        threads=3,
        ringbuffer="8M",
        low_latency=False,
        stop=False,
    )

    # 4. Resolve source and run strategy to produce MediaSession
    global _DRIVER, _SESSION
    host_ip = lan_ip(device) if device else "127.0.0.1"

    raw_dlna = spec.get("raw_dlna")
    if raw_dlna:
        raw_url = raw_dlna.get("url") or url
        raw_mime = raw_dlna.get("mime", "video/mp4")
        raw_didl = raw_dlna.get("didl") or didl_vod(raw_url, "Raw DLNA", raw_mime)
        session = MediaSession(
            local_url=raw_url,
            mime_type=raw_mime,
            meta=raw_didl,
            is_vod=True,
            strategy="raw-dlna",
            cleanups=[],
            title="Raw DLNA",
        )
    else:
        session = cast_session(args, ip=host_ip, caps=caps, tv=args.tv)

    _SESSION = session
    if not session:
        emit_event("outcome", result="failed", evidence="cast_session returned None", metrics={})
        emit_event("stopped", reason="session_creation_failed")
        sys.exit(1)

    emit_event(
        "resolved",
        source=session.meta if hasattr(session, "meta") else {},
        title=session.title,
    )
    emit_event(
        "strategy",
        id=session.strategy,
        rendition=getattr(session, "rendition", ""),
        params=params,
    )
    emit_event(
        "served",
        local_url=session.local_url,
        mime_type=session.mime_type,
        strategy=session.strategy,
    )

    # 5. Execute either Headless or Device Player session
    if not device:
        # Headless mode: print local_url for harness / tests and keep serving
        print(f"local_url={session.local_url}", flush=True)

        try:
            while not _STOP_EVENT.is_set():
                time.sleep(1.0)
        finally:
            try:
                session.cleanup()
            except Exception:
                pass
            emit_event("stopped", reason="headless_shutdown")
            sys.exit(0)
    elif caps.transport == "dlna":
        # DLNA Device mode (Gate 1.5 §1a)
        control_url = _dlna_control_for(args.tv, "")
        driver = DlnaDriver(args.tv, control_url=control_url)

        def _dlna_driver_stop():
            try:
                soap(control_url, "Stop", "<InstanceID>0</InstanceID>")
            except Exception:
                pass

        driver.stop = _dlna_driver_stop
        _DRIVER = driver

        def _dlna_telemetry_loop():
            playing_zero_t0 = None
            first_nonzero_t = None
            max_advance = 0.0
            has_outcome = False
            last_rec_ts = 0.0

            while not _STOP_EVENT.is_set():
                time.sleep(2.0)
                st = transport_state(control_url)
                pi = position_info(control_url)
                bytes_s = _PROXY_STATS.get("bytes_served", 0)
                cur_t = _parse_time_str(pi[0]) if pi and pi[0] != "?" else 0.0
                cur_dur = _parse_time_str(pi[1]) if pi and pi[1] != "?" else 0.0

                emit_event(
                    "telemetry",
                    state=st,
                    t=cur_t,
                    dur=cur_dur,
                    bytes_served=bytes_s,
                    raw={"state": st, "t": cur_t, "dur": cur_dur},
                )

                st_upper = (st or "").upper()
                if st_upper == "PLAYING":
                    if cur_t == 0.0:
                        if playing_zero_t0 is None:
                            playing_zero_t0 = time.monotonic()
                        elif (time.monotonic() - playing_zero_t0) >= 45.0 and not has_outcome:
                            dur_s = int(time.monotonic() - playing_zero_t0)
                            emit_event(
                                "outcome",
                                result="stalled",
                                evidence=f"renderer PLAYING, position 0:00 for {dur_s}s, {bytes_s} bytes served",
                                metrics={"bytes_served": bytes_s, "t": 0.0, "t_advance": 0.0},
                            )
                            has_outcome = True
                    else:
                        playing_zero_t0 = None
                        if first_nonzero_t is None:
                            first_nonzero_t = cur_t
                        advance = cur_t - first_nonzero_t
                        max_advance = max(max_advance, advance)
                        if max_advance >= 10.0 and not has_outcome:
                            emit_event(
                                "outcome",
                                result="playing",
                                evidence=f"renderer PLAYING, position advanced {max_advance:.1f}s >= 10.0s, {bytes_s} bytes served",
                                metrics={"bytes_served": bytes_s, "t": cur_t, "t_advance": max_advance},
                            )
                            has_outcome = True
                elif st_upper in ("STOPPED", "ERROR"):
                    if not has_outcome and max_advance < 10.0:
                        emit_event(
                            "outcome",
                            result="failed",
                            evidence=f"renderer state: {st} before playback started",
                            metrics={"bytes_served": bytes_s},
                        )
                        has_outcome = True

                # Check helper write_session outcome
                rec = read_session()
                if rec and rec.get("result"):
                    rec_ts = float(rec.get("updated") or rec.get("started") or time.time())
                    if rec_ts != last_rec_ts:
                        last_rec_ts = rec_ts
                        emit_event(
                            "outcome",
                            result=rec.get("result"),
                            evidence=rec.get("evidence"),
                            metrics=rec.get("metrics") or {},
                        )

        monitor_thread = threading.Thread(target=_dlna_telemetry_loop, daemon=True)
        monitor_thread.start()

        run_player_session(args, driver, session, is_cast=False)
    else:
        # Cast Device mode (Cast driver)
        driver = CastDriver(
            args.tv,
            port=args.cast_port,
            uuid=args.cast_uuid,
            model=args.cast_model,
            name=args.cast_name,
        )
        _DRIVER = driver

        # Telemetry monitor thread: stream slc.last & write_session outcomes into events.jsonl
        def _telemetry_loop():
            last_slc_at = 0.0
            last_rec_ts = 0.0
            classifier = OutcomeClassifier(is_blind=False, load_time=time.monotonic())
            while not _STOP_EVENT.is_set():
                time.sleep(0.5)
                # 1. Receiver status telemetry
                slc = getattr(driver, "slc", None)
                if slc and getattr(slc, "last", None):
                    slc_at = getattr(slc, "last_at", 0.0)
                    if slc_at != last_slc_at:
                        last_slc_at = slc_at
                        data = dict(slc.last)
                        st = data.get("state") or ""
                        t = float(data.get("t") or 0.0)
                        stalls = int(data.get("stalls") or 0)
                        raw_err = data.get("err") or ""
                        is_fatal = bool(raw_err and not raw_err.startswith("loading:") and "severity=1" not in raw_err.lower())
                        cur_err = raw_err if is_fatal else ""
                        res, evid, m = classifier.update(state=st, t=t, stalls=stalls, error=cur_err)
                        emit_event(
                            "telemetry",
                            state=st,
                            t=t,
                            stalls=stalls,
                            buf=data.get("buf", 0.0),
                            err=raw_err,
                            raw=data,
                        )

                # 2. Driver / session record outcome
                rec = read_session()
                if rec and rec.get("result"):
                    rec_ts = float(rec.get("updated") or rec.get("started") or time.time())
                    if rec_ts != last_rec_ts:
                        last_rec_ts = rec_ts
                        emit_event(
                            "outcome",
                            result=rec.get("result"),
                            evidence=rec.get("evidence"),
                            metrics=rec.get("metrics") or {},
                        )

        monitor_thread = threading.Thread(target=_telemetry_loop, daemon=True)
        monitor_thread.start()

        run_player_session(args, driver, session, is_cast=True)


if __name__ == "__main__":
    main()
