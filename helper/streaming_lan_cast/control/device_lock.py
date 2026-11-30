"""Device lock: once the owner locks casting to a device, every cast and re-cast goes to that device
only, whatever asks (popup, side panel, detected-videos list, Tune, a stale page). Enforced here in the
helper, not only in the extension, so no client can cast to the wrong device by mistake.

Kept in <slc_home>/device_lock.json ({"host": ..., "name": ...}) so it survives helper restarts.
"""

import json
import logging
import os
import threading
from typing import Dict, Optional

from ..config.paths import slc_home
from ..utils import log

_lock = threading.Lock()


def _path() -> str:
    return os.path.join(slc_home(), "device_lock.json")


def get_lock() -> Optional[Dict[str, str]]:
    """The locked device ({"host", "name"}), or None when casting isn't locked."""
    try:
        with open(_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("host"):
            return {"host": str(d["host"]), "name": str(d.get("name") or d["host"])}
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"device lock: unreadable ({e}); treating casting as locked to nothing", logging.WARNING)
    return None


def set_lock(host: str, name: str = "") -> Dict[str, str]:
    host = (host or "").strip()
    if not host:
        raise ValueError("no device to lock to")
    d = {"host": host, "name": (name or host).strip()}
    with _lock:
        tmp = _path() + ".tmp"
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, _path())
    log(f"device lock: casting locked to {d['name']} ({d['host']})")
    return d


def clear_lock() -> None:
    with _lock:
        try:
            os.remove(_path())
        except FileNotFoundError:
            pass
    log("device lock: unlocked")


def refuse(device_host: str) -> Optional[str]:
    """The reason a cast to device_host is refused, or None when it may go ahead."""
    lk = get_lock()
    if not lk:
        return None
    if (device_host or "").strip() == lk["host"]:
        return None
    return (f"Casting is locked to {lk['name']}. Unlock it in the extension to cast to another device.")
