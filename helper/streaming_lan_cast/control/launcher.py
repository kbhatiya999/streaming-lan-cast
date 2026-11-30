"""Process supervisor and detached worker launcher for streaming-lan-cast."""

import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from ..config import (
    FROZEN,
    PIDFILE,
    PROXY_ERR_FILE,
    PROXY_LOG,
)
from ..core.platform import PLATFORM
from ..core.session_record import clear_session
from ..drivers.cast import cast_quit
from ..drivers.dlna import _dlna_control_for, soap
from ..utils import (
    _child_python,
    _pid_is_proxy,
    _read_pidfile,
    _safe_unlink,
    _write_pidfile,
    kill_previous_proxy,
    log,
)


def build_cast_args(
    url: str,
    device: str,
    quality: str = "best",
    media: str = "",
    kind: str = "dlna",
    cast_info: Optional[Dict[str, Any]] = None,
    title: str = "",
    headers: Optional[List[str]] = None,
    dvr_urls: Optional[List[str]] = None,
    dvr_start: Optional[float] = None,
    start_at: Optional[float] = None,
    source_file: str = "",
    thumb: str = "",
    others: bool = False,
    awake: bool = True,
    meta: bool = True,
    profile: str = "",
    force_hls: bool = False,
    strategy: str = "",
    params: Optional[Dict[str, Any]] = None,
    pinned_by: str = "",
    hold: bool = False,
    queue_mode: str = "",
    fallback_media: str = "",
) -> List[str]:
    """Construct argument list for the detached cast worker process."""
    extra = ["--managed", url]
    if device:
        extra += ["--tv", device]
    if kind == "cast":
        extra += ["--cast"]
    else:
        extra += ["--proxy"]

    if queue_mode:
        extra += ["--queue-mode", queue_mode]

    if quality and quality != "best":
        extra += ["--quality", quality]
    if media:
        extra += ["--media-url", media]
    if fallback_media:
        extra += ["--fallback-media", fallback_media]

    if dvr_urls:
        extra += ["--dvr-media", json.dumps(dvr_urls[:4])]
        if dvr_start is not None and dvr_start >= 0:
            extra += ["--dvr-start", str(dvr_start)]
    elif start_at is not None and start_at >= 0:
        extra += ["--start-at", str(start_at)]

    if source_file:
        # the Source the control server probed and chose from (core/source.py JSON + the target)
        extra += ["--source", source_file]

    if title:
        extra += ["--title", title]
    if meta:
        extra += ["--meta"]
        if thumb and thumb.startswith(("http://", "https://")):
            extra += ["--thumb", thumb]
    if others:
        extra += ["--others"]
    if not awake:
        extra += ["--no-awake"]
    if profile:
        extra += ["--profile", profile]
    if force_hls:
        extra += ["--force-hls"]
    if strategy:
        extra += ["--strategy", strategy]
    if params:
        extra += ["--params", json.dumps(params)]
    if pinned_by:
        extra += ["--pinned-by", pinned_by]
    if hold:
        extra += ["--hold-quality"]

    cast_info = cast_info or {}
    if kind == "cast" and cast_info:
        if cast_info.get("port"):
            extra += ["--cast-port", str(cast_info["port"])]
        if cast_info.get("uuid"):
            extra += ["--cast-uuid", str(cast_info["uuid"])]
        if cast_info.get("name"):
            extra += ["--cast-name", str(cast_info["name"])]
        if cast_info.get("model"):
            extra += ["--cast-model", str(cast_info["model"])]
    if kind == "dlna" and cast_info and cast_info.get("control_url"):
        extra += ["--dlna-control", str(cast_info["control_url"])]

    return extra


def launch_proxy(
    extra: List[str],
    headers: Optional[List[str]] = None,
    self_script: Optional[str] = None,
) -> subprocess.Popen:
    """Spawn child proxy worker process detached from the current process group."""
    if not self_script:
        self_script = os.path.abspath(sys.argv[0])

    cmd = ([sys.executable] + extra) if FROZEN else [_child_python(), self_script] + extra

    try:
        out = open(PROXY_LOG, "w")
    except OSError:
        out = subprocess.DEVNULL

    kw: Dict[str, Any] = dict(
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        close_fds=True,
    )
    if headers:
        env = os.environ.copy()
        env["SLC_HEADERS"] = "\n".join(headers)
        kw["env"] = env

    kw.update(PLATFORM.get_detached_subprocess_kwargs())

    proc = subprocess.Popen(cmd, **kw)
    if out is not subprocess.DEVNULL:
        out.close()
    return proc


def spawn_proxy(
    extra: List[str],
    headers: Optional[List[str]] = None,
    self_script: Optional[str] = None,
) -> int:
    """Stop previous proxy and synchronously launch the new one, recording PID immediately."""
    kill_previous_proxy()
    # The previous cast's notices and session record describe that cast, not this one.
    _safe_unlink(PROXY_ERR_FILE)
    clear_session()
    proc = launch_proxy(extra, headers=headers, self_script=self_script)
    _write_pidfile(proc.pid)
    time.sleep(0.15)
    return proc.pid


def launch_stop(
    target_pid: int = 0,
    device: str = "",
    kind: str = "dlna",
    cast_info: Optional[Dict[str, Any]] = None,
    self_script: Optional[str] = None,
) -> None:
    """Launch detached --stop worker so TV disconnects cleanly without blocking."""
    argv = ["--stop"]
    if device:
        argv += ["--tv", device]
    if kind == "cast":
        argv += ["--cast"]
        cast_info = cast_info or {}
        if cast_info.get("port"):
            argv += ["--cast-port", str(cast_info["port"])]
        if cast_info.get("uuid"):
            argv += ["--cast-uuid", str(cast_info["uuid"])]
        if cast_info.get("name"):
            argv += ["--cast-name", str(cast_info["name"])]
        if cast_info.get("model"):
            argv += ["--cast-model", str(cast_info["model"])]
    if target_pid:
        argv += ["--kill-pid", str(target_pid)]

    launch_proxy(argv, self_script=self_script)
