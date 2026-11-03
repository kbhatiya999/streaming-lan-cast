"""Process management, PID file tracking, and CLI binary discovery."""

import atexit
import ctypes
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import List, Optional

from ..config import (
    FROZEN,
    IS_WIN,
    NO_WINDOW,
    PIDFILE,
    _AWAKE,
)
import logging

# Linux parent death signal
try:
    _LIBC = ctypes.CDLL("libc.so.6", use_errno=True) if sys.platform.startswith("linux") else None
except Exception:
    _LIBC = None


def _set_pdeathsig():
    """preexec_fn: PR_SET_PDEATHSIG=SIGKILL so the child cannot outlive us."""
    if _LIBC is not None:
        _LIBC.prctl(1, signal.SIGKILL, 0, 0, 0)


_PDEATHSIG = _set_pdeathsig if _LIBC is not None else None


def _streamlink_cmd(*args):
    """Command to run streamlink, supporting both standard python and frozen bundles."""
    if FROZEN:
        return [sys.executable, "--__sl", *args]
    return [sys.executable, "-m", "streamlink", *args]


def _child_python():
    """Interpreter to spawn child python processes with."""
    exe = sys.executable or "python3"
    if IS_WIN and exe.lower().endswith("python.exe"):
        w = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(w):
            return w
    return exe


def _safe_unlink(path):
    """Safely remove a file if it exists."""
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


PROXY_IDENT = "streaming-lan-cast"
PROXY_MODE_FLAGS = ("--proxy", "--cast")


def _proxy_image_name():
    return os.path.basename(sys.executable or "python").lower()


def _read_pidfile():
    try:
        with open(PIDFILE, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def _write_pidfile(pid):
    try:
        fd = os.open(PIDFILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(pid))
    except Exception:
        pass


def _remove_pidfile():
    pid = _read_pidfile()
    if pid is not None and pid != os.getpid():
        return
    _safe_unlink(PIDFILE)


def _arm_pidfile_cleanup():
    _write_pidfile(os.getpid())
    atexit.register(_remove_pidfile)

    def _term(_signum, _frame):
        _remove_pidfile()
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError, AttributeError):
        pass


def _pid_cmdline(pid):
    """Best-effort command line of a pid (Linux /proc, else `ps`); '' on failure."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return out.stdout or ""
    except Exception:
        return ""


def _pid_is_proxy(pid):
    """True only if `pid` is alive AND is one of OUR cast proxies."""
    if pid is None:
        return False
    if IS_WIN:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            creationflags=NO_WINDOW,
        )
        line = (out.stdout or "").strip().lower()
        if not line or "no tasks" in line:
            return False
        image = line.split('","', 1)[0].lstrip('"')
        return ("python" in image) or (image == _proxy_image_name())
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OSError, OverflowError):
        return False
    cmd = _pid_cmdline(pid).lower()
    return bool(cmd) and PROXY_IDENT in cmd and any(f in cmd for f in PROXY_MODE_FLAGS)


def kill_previous_proxy():
    """Terminate previous running proxy process if active."""
    pid = _read_pidfile()
    if pid is None or not _pid_is_proxy(pid):
        return
    if IS_WIN:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=NO_WINDOW,
        )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    logger = logging.getLogger("slc.cast")
    logger.info(f"resync: stopped previous proxy (pid {pid})")


def proxy_alive():
    return _pid_is_proxy(_read_pidfile())


def _keep_awake(why):
    """Keep system awake during media playback (caffeinate on macOS, etc.)."""
    if sys.platform == "darwin":
        try:
            p = subprocess.Popen(
                ["caffeinate", "-d", "-u", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _AWAKE["held"].append("caffeinate")
            return "caffeinate"
        except Exception:
            pass
    return ""


def _ytdlp_cmd():
    """Find yt-dlp executable prefix."""
    override = os.environ.get("SLC_YTDLP")
    if override and os.path.exists(override):
        return [override]
    local_bin = os.path.expanduser("~/.local/share/streaming-lan-cast/venv/bin/yt-dlp")
    if os.path.exists(local_bin):
        return [local_bin]
    which = shutil.which("yt-dlp")
    if which:
        return [which]
    return None


def _ffmpeg_bin():
    """Find ffmpeg binary path."""
    override = os.environ.get("SLC_FFMPEG")
    if override and os.path.exists(override):
        return override
    which = shutil.which("ffmpeg")
    if which:
        return which
    return None
