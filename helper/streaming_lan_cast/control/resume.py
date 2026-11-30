"""Resume points: where each finished video was when its cast last ran, so casting the same page again
(from the tab, the detected-videos list, or a switch) picks up there instead of at 0:00.

Kept in <slc_home>/resume.json as {page: {"t": seconds, "dur": seconds, "ts": epoch}}, newest 200 pages.
Only on-demand videos (a live stream has no point to come back to). A point in the first 30 s or the
last 60 s isn't kept: near the start there is nothing to skip, near the end the video was finished.
"""

import json
import logging
import os
import threading
import time
from typing import Optional

from ..config.paths import slc_home
from ..utils import log

_KEEP = 200
_lock = threading.Lock()
_last_write = {"at": 0.0}


def _path() -> str:
    return os.path.join(slc_home(), "resume.json")


def _key(url: str) -> str:
    return (url or "").split("#", 1)[0].strip()


def _load() -> dict:
    try:
        with open(_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d: dict) -> None:
    if len(d) > _KEEP:
        d = dict(sorted(d.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)[:_KEEP])
    tmp = _path() + ".tmp"
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, _path())


def note(url: str, t: float, dur: float, force: bool = False) -> None:
    """Record where the video at url is playing (throttled to one write per 10 s unless force)."""
    k = _key(url)
    if not k or t is None:
        return
    now = time.time()
    if not force and now - _last_write["at"] < 10:
        return
    with _lock:
        _last_write["at"] = now
        d = _load()
        if t < 30 or (dur and dur > 0 and t > dur - 60):
            if d.pop(k, None) is not None:
                _save(d)
            return
        d[k] = {"t": round(float(t), 1), "dur": round(float(dur or 0), 1), "ts": int(now)}
        try:
            _save(d)
        except OSError as e:
            log(f"resume: couldn't save ({e})", logging.DEBUG)


def point(url: str) -> Optional[float]:
    """Where to pick up the video at url, or None."""
    e = _load().get(_key(url))
    if not e:
        return None
    t = float(e.get("t") or 0)
    return t if t >= 30 else None


def forget(url: str) -> None:
    with _lock:
        d = _load()
        if d.pop(_key(url), None) is not None:
            _save(d)
