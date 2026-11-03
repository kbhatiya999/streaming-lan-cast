"""Command-line interface and dispatch entrypoints for streaming-lan-cast."""

import argparse
from contextlib import ExitStack
import json
import os
import signal
import subprocess
import sys
import time

from .config import (
    DEFAULT_TV,
    DEFAULT_URL,
    FROZEN,
    IS_WIN,
    NO_WINDOW,
    PIDFILE,
    PROXY_ERR_FILE,
    get_settings,
)
from .control.server import serve_control
from .core.engine import prepare_media_server
from .core.lifecycle import AppLifecycle
from .core.logging import LogManager
from .core.platform import PLATFORM
from .core.profile import DeviceProfileRegistry
from .core.session import DeviceCaps
from .drivers.cast import CastDriver, cast_quit
from .drivers.dlna import DlnaDriver, _dlna_control_for, soap
from .drivers.player import create_player
from .utils import (
    _arm_pidfile_cleanup,
    _install_safe_url_opener,
    _keep_awake,
    _pid_is_proxy,
    _read_pidfile,
    _safe_unlink,
    clear_cast_state,
    kill_previous_proxy,
    lan_ip,
    log,
)


def run_stop(args):
    target = int(args.kill_pid) if args.kill_pid.isdigit() else 0
    managed = bool(args.kill_pid)
    kind = "cast" if args.cast else "dlna"
    ctrl = getattr(args, "dlna_control", "") or (_dlna_control_for(args.tv, "") if not args.cast else "")
    player = create_player(
        kind=kind,
        target=args.tv,
        control_url=ctrl,
        port=args.cast_port,
        uuid=args.cast_uuid,
        model=args.cast_model,
        name=args.cast_name,
    )
    if (not args.cast) and ((not managed) or (target and _pid_is_proxy(target))):
        try:
            player.stop()
        except Exception:
            pass
        time.sleep(0.4)
    if managed:
        if target and _pid_is_proxy(target):
            if args.cast:
                try:
                    player.stop()
                except Exception:
                    pass
            PLATFORM.terminate_process_tree(target)
        if _read_pidfile() == target:
            _safe_unlink(PIDFILE)
    else:
        kill_previous_proxy()
        if args.cast:
            try:
                player.stop()
            except Exception:
                pass
        _safe_unlink(PIDFILE)
        clear_cast_state()
    return


def run_player_session(args, driver, session, is_cast=False):
    """Unified execution loop for active streaming session."""
    target_name = (getattr(args, "cast_name", "") or args.tv) if is_cast else args.tv
    proto_name = "cast" if is_cast else "dlna"

    with ExitStack() as stack:
        # LIFO execution: cleanups run in reverse order of registration
        # 1. State & PID cleanup
        stack.callback(clear_cast_state)
        stack.callback(_safe_unlink, PIDFILE)

        # 2. Driver stop
        if hasattr(driver, "stop"):
            def _safe_driver_stop():
                try:
                    driver.stop()
                except Exception:
                    pass
            stack.callback(_safe_driver_stop)

        # 3. MediaSession teardown (subprocesses, sockets, temp dirs)
        stack.callback(session.cleanup)

        # 4. System sleep assertion management
        if not getattr(args, "no_awake", False):
            held = _keep_awake(f"Casting to {target_name}")
            if held:
                stack.callback(PLATFORM.release_system_sleep, held)
                log("keeping the computer awake (active)")
            else:
                log("could not ask the system to stay awake; it may sleep during the cast")

        try:
            if is_cast:
                driver.connect()
                driver.play(session, args)
                driver.monitor(session, args)
            else:
                driver.play(session)
                driver.monitor(session)
        except KeyboardInterrupt:
            log(f"{proto_name}: playback interrupted by user")
        except Exception as e:
            log(f"{proto_name}: fatal error: {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()

    sys.exit(0)


def run_proxy(args):
    AppLifecycle.bootstrap(process_type="cast")
    control_url = _dlna_control_for(args.tv, getattr(args, "dlna_control", ""))
    if not control_url:
        log(f"dlna: {args.tv} serves no device description discovery can reach; is the TV on and on this network?")
        try:
            with open(PROXY_ERR_FILE, "w", encoding="utf-8") as ef:
                json.dump({"code": 503, "ts": time.time()}, ef)
        except OSError:
            pass
        _safe_unlink(PIDFILE)
        clear_cast_state()
        os._exit(1)
    log(f"TV AVTransport: {control_url}")

    if not args.managed:
        kill_previous_proxy()
    _arm_pidfile_cleanup()

    ip = lan_ip(args.tv)
    profile_override = getattr(args, "profile", "")
    if profile_override:
        profile = DeviceProfileRegistry.resolve(name=profile_override, model=profile_override)
    else:
        profile = DeviceProfileRegistry.resolve(name=getattr(args, "tv", ""))

    caps = DeviceCaps(can_dash=profile.can_dash, can_hls=profile.can_hls,
                      needs_clean_url=profile.needs_clean_url,
                      can_dlna_hls_vod=profile.can_dlna_hls_vod or getattr(args, "force_hls", False),
                      requires_segment_ranges=profile.requires_segment_ranges,
                      hls_mime_type=profile.hls_mime_type,
                      supported_codecs=profile.supported_codecs,
                      model=profile.name, profile=profile,
                      watch_policy=profile.watch_policy)
    session = prepare_media_server(args, ip, caps, tv=args.tv)
    driver = DlnaDriver(args.tv, control_url=control_url)
    run_player_session(args, driver, session, is_cast=False)


def run_cast(args):
    """Cast media to Google Cast device using Unified Media Engine."""
    AppLifecycle.bootstrap(process_type="cast")
    if not args.managed:
        kill_previous_proxy()
    _arm_pidfile_cleanup()

    ip = lan_ip(args.tv)
    profile_override = getattr(args, "profile", "")
    if profile_override:
        profile = DeviceProfileRegistry.resolve(name=profile_override, model=profile_override)
    else:
        profile = DeviceProfileRegistry.resolve(model=getattr(args, "cast_model", ""),
                                                name=getattr(args, "cast_name", ""))

    caps = DeviceCaps(can_dash=profile.can_dash, can_hls=True,
                      needs_clean_url=profile.needs_clean_url,
                      supported_codecs={"avc", "aac", "vp9"},
                      model=getattr(args, "cast_model", "") or profile.name,
                      profile=profile)
    session = prepare_media_server(args, ip, caps, tv=args.tv)
    driver = CastDriver(args.tv, port=args.cast_port, uuid=args.cast_uuid,
                        model=args.cast_model, name=args.cast_name)
    run_player_session(args, driver, session, is_cast=True)


def main():
    if FROZEN and len(sys.argv) > 1 and sys.argv[1] == "--__sl":
        sys.argv = ["streamlink"] + sys.argv[2:]
        from streamlink_cli.main import main as _sl_main
        sys.exit(_sl_main())

    settings = AppLifecycle.bootstrap(process_type="cli")
    ap = argparse.ArgumentParser(description="streaming-lan-cast helper")
    ap.add_argument("url", nargs="?", default=DEFAULT_URL, help="stream page URL (any site streamlink supports)")
    ap.add_argument("--tv", default=settings.device.default_tv or DEFAULT_TV, help="DLNA renderer IP (the extension sets this per device)")
    ap.add_argument("--dlna-control", default="", help=argparse.SUPPRESS)
    ap.add_argument("--quality", default=settings.playback.default_quality, help="streamlink quality (best, 720p60, ...)")
    ap.add_argument("--proxy", action="store_true", help="serve as MPEG-TS via our live HTTP server")
    ap.add_argument("--port", type=int, default=settings.network.proxy_port, help="local proxy port")
    ap.add_argument("--live-edge", type=int, default=settings.playback.live_edge, help="HLS segments behind live edge (1=lowest latency, default 2)")
    ap.add_argument("--threads", type=int, default=settings.playback.threads, help="segment download threads")
    ap.add_argument("--ringbuffer", default=settings.playback.ringbuffer, help="streamlink ringbuffer size")
    ap.add_argument("--low-latency", action="store_true", default=settings.playback.low_latency, help="aggressive: live-edge 1")
    ap.add_argument("--stop", action="store_true", help="just stop playback on the TV")
    ap.add_argument("--media-url", default="", help="direct media URL (HLS/DASH/file) to cast instead of resolving the page")
    ap.add_argument("--fallback-media", default="", help=argparse.SUPPRESS)
    ap.add_argument("--dvr-start", type=float, default=-1.0, help=argparse.SUPPRESS)
    ap.add_argument("--start-at", type=float, default=-1.0, help=argparse.SUPPRESS)
    ap.add_argument("--dvr-back", type=float, default=0.0, help=argparse.SUPPRESS)
    ap.add_argument("--dvr-window", type=float, default=0.0, help=argparse.SUPPRESS)
    ap.add_argument("--dvr-media", default="", help=argparse.SUPPRESS)
    ap.add_argument("--src-kind", default="", help=argparse.SUPPRESS)
    ap.add_argument("--src-vod", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src-ll", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--title", default="", help="title to show on the renderer (defaults to the URL)")
    ap.add_argument("--meta", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--thumb", default="", help=argparse.SUPPRESS)
    ap.add_argument("--others", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-awake", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--add-header", action="append", default=[], metavar="NAME=VALUE",
                    help="extra HTTP header for streamlink, repeatable (e.g. Referer=..., Cookie=...)")
    ap.add_argument("--insecure", action="store_true", help="don't verify TLS for the media fetch")
    ap.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--kill-pid", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--cast-port", type=int, default=8009, help=argparse.SUPPRESS)
    ap.add_argument("--cast-uuid", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast-name", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast-model", default="", help=argparse.SUPPRESS)
    ap.add_argument("--profile", default=settings.device.profile, help="device profile override (e.g. quest2, airscreen, bravia, webos)")
    ap.add_argument("--force-hls", action="store_true", default=settings.device.force_hls, help="force HLS delivery even on DLNA renderers")
    ap.add_argument("--serve", action="store_true", help="run the local control server for the browser extension")
    ap.add_argument("--control-port", type=int, default=settings.network.control_port, help="control server port (localhost)")
    args = ap.parse_args()
    if args.low_latency:
        args.live_edge = 1

    if args.serve:
        serve_control(args.control_port)
    elif args.stop:
        run_stop(args)
    elif args.cast:
        run_cast(args)
    elif args.proxy:
        run_proxy(args)


if __name__ == "__main__":
    main()
