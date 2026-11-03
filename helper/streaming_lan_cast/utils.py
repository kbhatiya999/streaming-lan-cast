"""Utility functions for process management, file safety, network, logging, and token security."""

import atexit
import ctypes
import getpass
import gzip
import http.server
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from .config import (
    HELPER_VERSION,
    IS_WIN,
    LOGFILE,
    LOG_MAX,
    NO_WINDOW,
    PIDFILE,
    STATEFILE,
    TOKEN_DIR,
    TOKEN_FILE,
    _AWAKE,
    FROZEN,
)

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


def log(msg, level=logging.INFO, subsystem=None):
    """Log message with smart filtering, rotating file logging, and memory ringbuffer."""
    try:
        from .core.logging import LogManager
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


def _rotate_log_on_version_change():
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


def _safe_unlink(path):
    """Safely remove a file if it exists."""
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _install_safe_url_opener():
    """Block dangerous URL protocols (file://, ftp://, etc.)."""
    class _SafeOpener(urllib.request.OpenerDirector):
        def __init__(self):
            super().__init__()
            self.add_handler(urllib.request.HTTPHandler())
            self.add_handler(urllib.request.HTTPSHandler())

        def open(self, fullurl, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT):
            u = fullurl.full_url if isinstance(fullurl, urllib.request.Request) else str(fullurl)
            p = urllib.parse.urlsplit(u).scheme.lower()
            if p not in ("http", "https"):
                raise urllib.error.URLError(f"blocked protocol: {p}://")
            return super().open(fullurl, data=data, timeout=timeout)

    urllib.request.install_opener(_SafeOpener())


# PID management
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
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=3)
        return out.stdout or ""
    except Exception:
        return ""


def _pid_is_proxy(pid):
    """True only if `pid` is alive AND is one of OUR cast proxies."""
    if pid is None:
        return False
    if IS_WIN:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, creationflags=NO_WINDOW)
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
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=NO_WINDOW)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    log(f"resync: stopped previous proxy (pid {pid})")


def proxy_alive():
    return _pid_is_proxy(_read_pidfile())


# State management
def _empty_cast_state():
    return {"active": False, "device": "", "target": "", "page_url": "", "started": 0}


def save_cast_state(d, grace_until=0.0):
    try:
        st = dict(d or {})
        st["saved_at"] = time.time()
        if grace_until > 0:
            st["grace_until"] = grace_until
        tmp = STATEFILE + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, STATEFILE)
    except Exception:
        pass


def load_cast_state():
    try:
        with open(STATEFILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return _empty_cast_state()


def clear_cast_state():
    save_cast_state(_empty_cast_state())


# Auth token management
def load_or_create_token():
    """Load or generate the shared authentication secret token."""
    os.makedirs(TOKEN_DIR, exist_ok=True)
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                tok = f.read().strip()
                if len(tok) >= 16:
                    return tok
        except Exception:
            pass
    tok = secrets.token_hex(16)
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    except Exception as e:
        log(f"token: could not write {TOKEN_FILE}: {e}")
    return tok


def secure_token_file():
    """Harden the token file to owner-only and report whether it is safe.
    Returns (ok, detail). POSIX: chmod 600 + verify no group/other bits (ok=False if it
    stays loose -> caller refuses to serve). Windows: restrict the ACL to the current user
    (best-effort; the user-profile ACL already scopes it, so Windows never hard-fails)."""
    if IS_WIN:
        try:
            import getpass
            user = getpass.getuser()
            r = subprocess.run(
                ["icacls", TOKEN_FILE, "/inheritance:r", "/grant:r", f"{user}:(F)"],
                capture_output=True, text=True, creationflags=NO_WINDOW)
            if r.returncode == 0:
                return True, f"ACL restricted to {user}"
            return True, f"icacls rc={r.returncode}; user-profile ACL still applies"
        except Exception as e:
            return True, f"icacls skipped ({type(e).__name__}); user-profile ACL still applies"
    # POSIX
    try:
        os.chmod(TOKEN_DIR, 0o700)
    except OSError:
        pass
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError as e:
        log(f"token chmod failed: {e}")
    try:
        mode = os.stat(TOKEN_FILE).st_mode & 0o777
    except OSError as e:
        return True, f"stat failed, skipping check ({e})"
    if mode & 0o077:
        return False, f"group/other-accessible (mode {oct(mode)})"
    return True, f"owner-only (mode {oct(mode)})"


# Network IP resolution
def lan_ip(target):
    """Find our local LAN IP address that routes to target."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((target or "8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _tcp_open(host, port, timeout=4):
    """Check if TCP host:port is reachable."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _cf_get(url, headers=None, timeout=12):
    """HTTP GET using urllib or curl_cffi fallback."""
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0")
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return r.status, body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        pass
    # Try curl_cffi fallback
    try:
        from curl_cffi import requests as c_req
        res = c_req.get(url, headers=hdrs, timeout=timeout, impersonate="chrome")
        return res.status_code, res.text
    except Exception:
        return 0, ""


def _headers_list_to_map(headers):
    """Convert ['Name=Val', ...] list into {Name: Val} map."""
    m = {}
    for h in headers or []:
        if "=" in h:
            k, v = h.split("=", 1)
            m[k.strip()] = v.strip()
    return m


def _write_header_config(headers):
    """Write streamlink config file containing HTTP headers."""
    if not headers:
        return ""
    try:
        fd, path = tempfile.mkstemp(prefix="slc-hdr-", suffix=".cfg")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for h in headers:
                if "=" in h:
                    k, v = h.split("=", 1)
                    f.write(f"http-header={k.strip()}={v.strip()}\n")
        return path
    except Exception:
        return ""


def _redact_url(url):
    """Redact sensitive query tokens from URL for safe logging."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return url[:60]


def _safe_quality(value):
    """Sanitize quality input string."""
    q = (value or "").strip()
    if re.match(r"^[A-Za-z0-9_+-]+$", q):
        return q
    return "best"


def _ver_at_least(ver, want):
    """Compare version tuple e.g. (1, 36)."""
    if not ver:
        return False
    try:
        if isinstance(ver, str):
            parts = tuple(int(x) for x in ver.split(".")[:2])
        elif isinstance(ver, (list, tuple)):
            parts = tuple(int(x) for x in ver[:2])
        else:
            return False
        return parts >= want
    except Exception:
        return False


# Keep awake system
def _keep_awake(why):
    """Keep system awake during media playback (caffeinate on macOS, etc.)."""
    if sys.platform == "darwin":
        try:
            p = subprocess.Popen(["caffeinate", "-d", "-u", "-w", str(os.getpid())],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _AWAKE["held"].append("caffeinate")
            return "caffeinate"
        except Exception:
            pass
    return ""


# External binaries discovery
def _ytdlp_cmd():
    """Find yt-dlp executable prefix."""
    override = os.environ.get("SLC_YTDLP")
    if override and os.path.exists(override):
        return [override]
    # Check venv / local bin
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
