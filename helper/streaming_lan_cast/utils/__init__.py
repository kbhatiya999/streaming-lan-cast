"""General utilities for streaming-lan-cast (process, network, security, and state)."""

from .network import (
    _cf_get,
    _headers_list_to_map,
    _install_safe_url_opener,
    _redact_url,
    _safe_quality,
    _tcp_open,
    _ver_at_least,
    _write_header_config,
    find_available_port,
    lan_ip,
)
from .process import (
    _PDEATHSIG,
    _arm_pidfile_cleanup,
    _child_python,
    _ffmpeg_bin,
    _keep_awake,
    _pid_cmdline,
    _pid_is_proxy,
    _proxy_image_name,
    _read_pidfile,
    _remove_pidfile,
    _safe_unlink,
    _set_pdeathsig,
    _streamlink_cmd,
    _write_pidfile,
    _ytdlp_cmd,
    kill_previous_proxy,
    proxy_alive,
)
from .security import (
    load_or_create_token,
    secure_token_file,
)
from .state import (
    _empty_cast_state,
    clear_cast_state,
    load_cast_state,
    save_cast_state,
)

import logging
import os
import re
import sys

from ..config import (
    HELPER_VERSION,
    LOGFILE,
    LOG_MAX,
)


def log(msg: str, level: int = logging.INFO, subsystem: str = None) -> None:
    """Log message with smart filtering, rotating file logging, and memory ringbuffer."""
    try:
        from ..core.logging import LogManager

        if not LogManager.is_initialized():
            proc_type = "cast" if ("--tv" in sys.argv or "--cast" in sys.argv or "--proxy" in sys.argv) else "daemon"
            LogManager.setup(process_type=proc_type)
        if subsystem is None:
            m = re.match(r"^([a-zA-Z0-9_-]+):\s*(.*)$", str(msg))
            if m and m.group(1).lower() in ("control", "dlna", "cast", "qualities", "media", "rewind", "recording", "devices"):
                subsystem = m.group(1).lower()
                msg = m.group(2)
            else:
                subsystem = "cast"
        logger = LogManager.get_logger(subsystem)
        logger.log(level, msg)
    except Exception:
        try:
            print(f"[{subsystem or 'cast'}] {msg}", flush=True)
        except Exception:
            pass


def _rotate_log_on_version_change() -> None:
    """Archive old logs when version updates."""
    try:
        size = os.path.getsize(LOGFILE)
    except OSError:
        return
    if size == 0:
        return
    try:
        with open(LOGFILE, "rb") as f:
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8", "replace").splitlines()
        last = next((ln for ln in reversed(tail) if ln.strip()), "")
        m = re.search(r"\[([0-9]+\.[0-9]+\.[0-9]+)\]", last)
        if m and m.group(1) != HELPER_VERSION:
            os.replace(LOGFILE, LOGFILE + ".old")
    except Exception:
        pass


__all__ = [
    "LogManager",
    "_PDEATHSIG",
    "_arm_pidfile_cleanup",
    "_cf_get",
    "_child_python",
    "_empty_cast_state",
    "_ffmpeg_bin",
    "_headers_list_to_map",
    "_install_safe_url_opener",
    "_keep_awake",
    "_pid_cmdline",
    "_pid_is_proxy",
    "_proxy_image_name",
    "_read_pidfile",
    "_redact_url",
    "_remove_pidfile",
    "_rotate_log_on_version_change",
    "_safe_quality",
    "_safe_unlink",
    "_set_pdeathsig",
    "_streamlink_cmd",
    "_tcp_open",
    "_ver_at_least",
    "_write_header_config",
    "_write_pidfile",
    "_ytdlp_cmd",
    "clear_cast_state",
    "find_available_port",
    "kill_previous_proxy",
    "lan_ip",
    "load_cast_state",
    "load_or_create_token",
    "log",
    "proxy_alive",
    "save_cast_state",
    "secure_token_file",
]
