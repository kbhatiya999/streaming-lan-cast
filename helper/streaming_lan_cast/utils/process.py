"""Process management, PID file tracking, and CLI binary discovery."""

import atexit
import glob
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import List, Optional

from ..config import (
    FROZEN,
    NO_WINDOW,
    PIDFILE,
    _AWAKE,
)
from ..core.platform import PLATFORM

_PDEATHSIG = PLATFORM.get_pdeathsig_preexec_fn()
_set_pdeathsig = _PDEATHSIG


def _streamlink_cmd(*args):
    """Command to run streamlink, supporting both standard python and frozen bundles."""
    if FROZEN:
        return [sys.executable, "--__sl", *args]
    return [sys.executable, "-m", "streamlink", *args]


_plugin_seen = {}


def streamlink_has_plugin(url):
    """Whether streamlink has a plugin for url (Twitch, Kick, YouTube, an .m3u8 ...), checked offline.

    Without a plugin, streamlink still sends a request to the page to follow redirects, from a Python
    client that isn't the browser: a second visitor the site can notice. Callers skip streamlink then.
    `--can-handle-url-no-redirect` matches the URL against the plugins without any network access."""
    import logging
    import urllib.parse
    sp = urllib.parse.urlsplit(url or "")
    key = (sp.hostname or "", sp.path.rsplit(".", 1)[-1].lower() if "." in sp.path.rsplit("/", 1)[-1] else "")
    if key in _plugin_seen:
        return _plugin_seen[key]
    try:
        ok = subprocess.run(_streamlink_cmd("--can-handle-url-no-redirect", url), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=20, creationflags=NO_WINDOW).returncode == 0
    except Exception as e:
        from . import log
        log(f"streamlink: plugin check failed ({type(e).__name__}); not running it on {key[0]}", logging.DEBUG)
        return False
    _plugin_seen[key] = ok
    if not ok:
        from . import log
        log(f"streamlink: no plugin for {key[0]}; not running it (it would visit the page itself)", logging.DEBUG)
    return ok


def _child_python():
    """Interpreter to spawn child python processes with."""
    return PLATFORM.get_python_gui_executable()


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
    """Best-effort command line of a pid; '' on failure."""
    return PLATFORM.get_process_cmdline(pid)


def _pid_is_proxy(pid):
    """True only if `pid` is alive AND is one of OUR cast proxies."""
    if pid is None or not PLATFORM.is_process_alive(pid):
        return False
    cmd = PLATFORM.get_process_cmdline(pid).lower()
    return bool(cmd) and PROXY_IDENT in cmd and any(f in cmd for f in PROXY_MODE_FLAGS)


def kill_previous_proxy():
    """Terminate previous running proxy process if active."""
    pid = _read_pidfile()
    if pid is None or not _pid_is_proxy(pid):
        return
    PLATFORM.terminate_process_tree(pid)
    logger = logging.getLogger("slc.cast")
    logger.info(f"resync: stopped previous proxy (pid {pid})")


def proxy_alive():
    return _pid_is_proxy(_read_pidfile())


def _keep_awake(why):
    """Keep system awake during media playback."""
    return PLATFORM.prevent_system_sleep(why)


def _runtime_bin_dirs() -> List[str]:
    """Candidate tool directories (JS runtimes for yt-dlp, homebrew, mise, nvm) missing under launchd."""
    home = os.path.expanduser("~")
    cands = [
        os.path.join(home, ".local", "share", "mise", "installs", "node", "latest", "bin"),
        *sorted(glob.glob(os.path.join(home, ".local", "share", "mise", "installs", "node", "*", "bin")), reverse=True),
        *sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin")), reverse=True),
        os.path.join(home, ".deno", "bin"),
        os.path.join(home, ".bun", "bin"),
        os.path.join(home, ".local", "share", "mise", "shims"),
        os.path.join(home, ".local", "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    seen = set()
    out = []
    for d in cands:
        if d and d not in seen and os.path.isdir(d):
            seen.add(d)
            out.append(d)
    return out


def ensure_runtime_path() -> str:
    """Ensure node/deno/homebrew tool dirs are in os.environ['PATH'] (needed when launchd spawns daemon)."""
    cur = os.environ.get("PATH") or ""
    parts = [p for p in cur.split(os.pathsep) if p]
    present = set(parts)
    added = [d for d in _runtime_bin_dirs() if d not in present]
    if added:
        new_path = os.pathsep.join(added + parts)
        os.environ["PATH"] = new_path
        return new_path
    return cur


def _ytdlp_env(base_env: Optional[dict] = None) -> dict:
    """Build subprocess environment with JS runtime directories in PATH for yt-dlp EJS challenges."""
    env = dict(os.environ if base_env is None else base_env)
    cur = env.get("PATH") or ""
    parts = [p for p in cur.split(os.pathsep) if p]
    present = set(parts)
    added = [d for d in _runtime_bin_dirs() if d not in present]
    if added:
        env["PATH"] = os.pathsep.join(added + parts)
    return env


def _ytdlp_cmd():
    """Find yt-dlp executable prefix (also ensuring JS runtimes on PATH)."""
    ensure_runtime_path()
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
    """Path to ffmpeg, or None: SLC_FFMPEG, else the binary shipped next to the helper (beside the
    executable, or in the install directory that holds this package; the installer links one there),
    else PATH, else the usual Homebrew/system locations. The helper runs under launchd with
    PATH=/usr/bin:/bin:/usr/sbin:/sbin, so PATH alone finds nothing on most Macs: the package split lost
    the "next to the helper" lookup and with it every ffmpeg path (remux, transcode) went dark."""
    override = os.environ.get("SLC_FFMPEG")
    if override and os.path.exists(override):
        return override
    pkg_parent = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for d in (os.path.dirname(sys.executable or ""), pkg_parent):
        for name in ("ffmpeg", "ffmpeg.exe"):
            p = os.path.join(d, name)
            if d and os.path.exists(p):
                return p
    which = shutil.which("ffmpeg")
    if which:
        return which
    for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if os.path.exists(p):
            return p
    return None
