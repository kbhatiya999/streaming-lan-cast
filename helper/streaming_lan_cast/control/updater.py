"""Self-update and background version check engine for streaming-lan-cast."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from ..config import (
    FROZEN,
    HELPER_VERSION,
    IS_WIN,
    TOKEN_DIR,
    VERSION_URL,
)
from ..utils import _safe_unlink, log

UPDATE_PUBKEY = "a18d82c98a4aebea3948a5bba222a43869998a168f27b626647a11d71c440029"
UPDATE_DOMAIN = b"slc-update-v1\n"       # prefixed to the signed content, so the key signs nothing else
SETTINGS_FILE = os.path.join(TOKEN_DIR, "settings.json")
UPDATE_DIR = os.path.join(TOKEN_DIR, "update")
UPDATE_MARK = os.path.join(UPDATE_DIR, "pending.json")   # written before an install, read by the next start
UPDATE_LAST = os.path.join(UPDATE_DIR, "last.json")      # the last update that took, for the popup's notice
UPDATE_STATE = os.path.join(UPDATE_DIR, "state.json")    # install attempts per version
UPDATE_IDLE_SECS = float(os.environ.get("SLC_UPDATE_IDLE") or 600)
UPDATE_MAX_BYTES = 300 * 1024 * 1024
UPDATE_TRIES = 2                         # attempts per version before it is left alone

_UPDATE: Dict[str, Any] = {
    "latest": "",
    "min_ext": "",
    "block": None,
    "failed": None,
    "updated": None,
}
_ACTIVITY: Dict[str, float] = {"at": time.monotonic()}
_UPDATE_LOCK = threading.Lock()


def record_activity() -> None:
    """Record non-ping activity from the extension to avoid interrupting user casts/actions."""
    _ACTIVITY["at"] = time.monotonic()


def _ed25519_verify(pub: bytes, msg: bytes, sig: bytes) -> bool:
    """RFC 8032 Ed25519 verification ([S]B == R + [k]A) in plain integer arithmetic."""
    p = 2 ** 255 - 19
    q = 2 ** 252 + 27742317777372353535851937790883648493
    d = -121665 * pow(121666, p - 2, p) % p
    sqrt_m1 = pow(2, (p - 1) // 4, p)

    def recover_x(y: int, sign: int) -> Optional[int]:
        if y >= p:
            return None
        x2 = (y * y - 1) * pow(d * y * y + 1, p - 2, p) % p
        if x2 == 0:
            return None if sign else 0
        x = pow(x2, (p + 3) // 8, p)
        if (x * x - x2) % p:
            x = x * sqrt_m1 % p
        if (x * x - x2) % p:
            return None
        return p - x if (x & 1) != sign else x

    def add(a, b):
        A = (a[1] - a[0]) * (b[1] - b[0]) % p
        B = (a[1] + a[0]) * (b[1] + b[0]) % p
        C = 2 * a[3] * b[3] * d % p
        D = 2 * a[2] * b[2] % p
        E, F, G, H = B - A, D - C, D + C, B + A
        return (E * F % p, G * H % p, F * G % p, E * H % p)

    def mul(n: int, pt):
        acc = (0, 1, 1, 0)
        while n:
            if n & 1:
                acc = add(acc, pt)
            pt = add(pt, pt)
            n >>= 1
        return acc

    def point(b: bytes):
        y = int.from_bytes(b, "little")
        sign, y = y >> 255, y & ((1 << 255) - 1)
        x = recover_x(y, sign)
        return None if x is None else (x, y, 1, x * y % p)

    if len(pub) != 32 or len(sig) != 64:
        return False
    by = 4 * pow(5, p - 2, p) % p
    bx = recover_x(by, 0)
    base = (bx, by, 1, bx * by % p)
    A, R = point(pub), point(sig[:32])
    s_ = int.from_bytes(sig[32:], "little")
    if A is None or R is None or s_ >= q:
        return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % q
    lhs, rhs = mul(s_, base), add(R, mul(k, A))
    return (lhs[0] * rhs[2] - rhs[0] * lhs[2]) % p == 0 and (lhs[1] * rhs[2] - rhs[1] * lhs[2]) % p == 0


def _update_block_ok(block: Dict[str, Any]) -> bool:
    """True when the update block carries the release key's signature over the rest of itself."""
    try:
        body = {k: v for k, v in block.items() if k != "sig"}
        msg = UPDATE_DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        key = os.environ.get("SLC_UPDATE_KEY") or UPDATE_PUBKEY
        return _ed25519_verify(bytes.fromhex(key), msg, bytes.fromhex(str(block.get("sig") or "")))
    except (ValueError, TypeError, AttributeError):
        return False


def _ver_tuple(v: Any) -> Tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:3]) or (0,)


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: str, data: Dict[str, Any]) -> None:
    """Owner-only, replaced in one step so a reader never sees half a file."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def get_auto_update_setting() -> bool:
    return _read_json(SETTINGS_FILE).get("auto_update") is True


def set_auto_update_setting(enabled: bool) -> None:
    st = _read_json(SETTINGS_FILE)
    st["auto_update"] = bool(enabled)
    _write_json(SETTINGS_FILE, st)
    log(f"settings: automatic helper updates {'on' if enabled else 'off'}")


def _self_update_blocker() -> str:
    """Why this helper does not update itself ('' when it does): turned off in the settings or by
    SLC_AUTO_UPDATE=0, a source checkout (which updates through git), a file it cannot replace, or
    a frozen build other than the Windows one."""
    if os.environ.get("SLC_AUTO_UPDATE", "").strip() == "0":
        return "env"
    if not get_auto_update_setting():
        return "setting"
    if FROZEN:
        return "" if IS_WIN else "platform"
    here = os.path.abspath(__file__)
    d = os.path.dirname(here)
    if os.path.exists(os.path.join(d, ".git")) or os.path.exists(os.path.join(os.path.dirname(d), ".git")):
        return "source"
    if not (os.access(here, os.W_OK) and os.access(d, os.W_OK)):
        return "readonly"
    return ""


def _pending_update() -> Tuple[str, Optional[Dict[str, Any]]]:
    """(version, file entry) of a verified update newer than this helper for this platform, else
    ('', None). Outside a test run (SLC_UPDATE_URL) the file has to come over https."""
    b = _UPDATE.get("block") or {}
    ver = str(b.get("version") or "")
    if not ver or _ver_tuple(ver) <= _ver_tuple(HELPER_VERSION):
        return "", None
    entry = (b.get("files") or {}).get("windows" if FROZEN else "python")
    if not isinstance(entry, dict):
        return "", None
    url = str(entry.get("url") or "")
    if not (url.startswith("https://") or (os.environ.get("SLC_UPDATE_URL") and url.startswith("http://"))):
        return "", None
    return ver, entry


def _fetch_update(entry: Dict[str, Any], dest: str) -> None:
    """Download entry's url to dest, checking its size and SHA-256 against the signed entry."""
    want, size = str(entry.get("sha256") or "").lower(), int(entry.get("size") or 0)
    if not re.fullmatch(r"[0-9a-f]{64}", want) or not 0 < size <= UPDATE_MAX_BYTES:
        raise ValueError("the entry has no usable hash or size")
    part, h, got = dest + ".part", hashlib.sha256(), 0
    req = urllib.request.Request(entry["url"], headers={"User-Agent": f"streaming-lan-cast/{HELPER_VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                got += len(chunk)
                if got > size:
                    raise ValueError("the download is larger than the signed size")
                h.update(chunk)
                f.write(chunk)
        if got != size or h.hexdigest() != want:
            raise ValueError("the download does not match the signed hash")
        os.replace(part, dest)
    finally:
        _safe_unlink(part)


def _apply_python_update(entry: Dict[str, Any], ver: str) -> None:
    """Replace helper script with the new helper and restart in place."""
    # Find entrypoint script
    parent_helper = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "streaming-lan-cast-helper.py",
    )
    here = parent_helper if os.path.exists(parent_helper) else os.path.abspath(sys.argv[0])
    new = here + ".new"
    py = sys.executable
    try:
        _fetch_update(entry, new)
        r = subprocess.run([py, "-m", "py_compile", new], capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError("the new helper does not compile")
        pip = [x for x in (entry.get("pip") or []) if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(x))]
        if pip:
            r = subprocess.run([py, "-m", "pip", "install", "--quiet", *pip],
                               capture_output=True, text=True, timeout=900)
            if r.returncode:
                raise RuntimeError(f"pip could not install its dependencies: {(r.stderr or '').strip()[-120:]}")
        r = subprocess.run([py, new, "--self-check"], capture_output=True, text=True, timeout=120)
        said = (r.stdout or "").strip()
        if r.returncode or said != ver:
            raise RuntimeError(f"the new helper's self-check reported {said[:40]!r} ({(r.stderr or '').strip()[-120:]})")
        shutil.copy2(here, here + ".prev")
        _write_json(UPDATE_MARK, {"from": HELPER_VERSION, "to": ver, "at": time.time(), "boots": 0})
        os.replace(new, here)
    finally:
        _safe_unlink(new)
    log(f"update: {ver} installed over {HELPER_VERSION}; restarting")
    os.execv(py, [py, here] + sys.argv[1:])


def _apply_windows_update(entry: Dict[str, Any], ver: str) -> None:
    """Run the new installer silently and exit, so its files are free to replace."""
    exe = os.path.join(UPDATE_DIR, f"Streaming-LAN-Cast-Setup-{ver}.exe")
    os.makedirs(UPDATE_DIR, mode=0o700, exist_ok=True)
    _fetch_update(entry, exe)
    _write_json(UPDATE_MARK, {"from": HELPER_VERSION, "to": ver, "at": time.time(), "boots": 0})
    setup_log = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-update.log")
    argv = [exe, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/LOG={setup_log}"]
    detached = 0x00000008 | 0x00000200
    try:
        subprocess.Popen(argv, creationflags=detached | 0x01000000, close_fds=True)
    except OSError:
        subprocess.Popen(argv, creationflags=detached, close_fds=True)
    log(f"update: the {ver} installer is running (setup log {setup_log}); this helper exits for it")
    time.sleep(0.5)
    os._exit(0)


def update_ready() -> Tuple[str, Optional[Dict[str, Any]]]:
    """(version, entry) of a verified update this helper could install now if asked."""
    ver, entry = _pending_update()
    if not entry or _self_update_blocker() not in ("", "setting"):
        return "", None
    return ver, entry


def install_update(ver: str, entry: Dict[str, Any], asked: bool = False) -> None:
    """Install ver. The automatic loop gives a version UPDATE_TRIES attempts."""
    if not _UPDATE_LOCK.acquire(blocking=False):
        return
    try:
        st = _read_json(UPDATE_STATE)
        tried = st.setdefault("tried", {})
        if not asked and (ver in st.get("gave_up", []) or int(tried.get(ver, 0)) >= UPDATE_TRIES):
            _UPDATE["failed"] = ver
            return
        tried[ver] = int(tried.get(ver, 0)) + 1
        _write_json(UPDATE_STATE, st)
        how = "asked from the popup" if asked else f"attempt {tried[ver]} of {UPDATE_TRIES}"
        log(f"update: installing {ver} over {HELPER_VERSION} ({how})")
        (_apply_windows_update if FROZEN else _apply_python_update)(entry, ver)
    except Exception as e:
        _UPDATE["failed"] = ver
        log(f"update: {ver} not installed: {type(e).__name__}: {str(e)[:160]}")
    finally:
        _UPDATE_LOCK.release()


def _maybe_self_update(is_idle: Callable[[], bool]) -> None:
    ver, entry = _pending_update()
    if not entry or _self_update_blocker() or not is_idle():
        return
    install_update(ver, entry)


def note_update_outcome() -> None:
    """At start, settle an update the previous process began."""
    m = _read_json(UPDATE_MARK)
    if not m:
        last = _read_json(UPDATE_LAST)
        if last.get("to") == HELPER_VERSION and time.time() - float(last.get("at") or 0) < 3 * 86400:
            _UPDATE["updated"] = {"from": last.get("from"), "to": last.get("to")}
        return
    to, frm = str(m.get("to") or ""), str(m.get("from") or "")
    if to != HELPER_VERSION:
        _UPDATE["failed"] = to
        _safe_unlink(UPDATE_MARK)
        log(f"update: {to} did not take; still running {HELPER_VERSION}")
        return
    parent_helper = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "streaming-lan-cast-helper.py",
    )
    here = parent_helper if os.path.exists(parent_helper) else os.path.abspath(sys.argv[0])
    boots = int(m.get("boots") or 0) + 1
    if not FROZEN and boots > 3 and os.path.exists(here + ".prev"):
        st = _read_json(UPDATE_STATE)
        st.setdefault("gave_up", []).append(to)
        _write_json(UPDATE_STATE, st)
        _safe_unlink(UPDATE_MARK)
        log(f"update: {to} stopped {boots - 1} times right after starting; going back to {frm}")
        os.replace(here + ".prev", here)
        os.execv(sys.executable, [sys.executable, here] + sys.argv[1:])
    m["boots"] = boots
    _write_json(UPDATE_MARK, m)
    if boots == 1:
        log(f"update: now running {to} (was {frm})")
    _UPDATE["updated"] = {"from": frm, "to": to}

    def _settle():
        time.sleep(120)
        _write_json(UPDATE_LAST, {"from": frm, "to": to, "at": m.get("at") or time.time()})
        _safe_unlink(UPDATE_MARK)
    threading.Thread(target=_settle, daemon=True).start()


def check_latest_version() -> None:
    """Best-effort background check of the published version manifest."""
    try:
        url = os.environ.get("SLC_UPDATE_URL") or VERSION_URL
        req = urllib.request.Request(url, headers={"User-Agent": f"streaming-lan-cast/{HELPER_VERSION}"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read(65536).decode("utf-8", "replace"))
        latest = str(data.get("helper", "")).strip()
        if re.match(r"^\d+\.\d+", latest):
            _UPDATE["latest"] = latest
            _UPDATE["min_ext"] = str(data.get("min_extension", "") or "").strip()
        block = data.get("update")
        if isinstance(block, dict) and _update_block_ok(block):
            _UPDATE["block"] = block
        elif block:
            _UPDATE["block"] = None
            log("update: the published update block does not carry a valid signature; ignoring it")
    except Exception:
        pass


def update_check_loop(is_idle: Optional[Callable[[], bool]] = None, shutdown_event: Optional[threading.Event] = None) -> None:
    """Checks the manifest every few hours. Between checks, a verified update is installed when idle."""
    if isinstance(is_idle, threading.Event) and shutdown_event is None:
        shutdown_event = is_idle
        is_idle = None
    every = float(os.environ.get("SLC_UPDATE_EVERY") or 6 * 3600)
    while shutdown_event is None or not shutdown_event.is_set():
        check_latest_version()
        deadline = time.monotonic() + every
        while shutdown_event is None or not shutdown_event.is_set():
            if is_idle is not None:
                _maybe_self_update(is_idle)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sleep_duration = min(300.0, left)
            if shutdown_event:
                if shutdown_event.wait(timeout=sleep_duration):
                    return
            else:
                time.sleep(sleep_duration)


def get_update_state() -> Dict[str, Any]:
    """Summary of updater state for /ping endpoint."""
    ready, entry = update_ready()
    off = _self_update_blocker()
    return {
        "latest": _UPDATE.get("latest", ""),
        "min_ext": _UPDATE.get("min_ext", ""),
        "auto_update": get_auto_update_setting(),
        "auto_update_off": off if off and off != "setting" else None,
        "updated": _UPDATE.get("updated"),
        "update_failed": _UPDATE.get("failed"),
        "update_ready": ready if entry else None,
    }
