"""Legacy state file persistence for streaming-lan-cast."""

import json
import os
import time
from typing import Any, Dict, Optional

from ..config import PROXY_ERR_FILE, STATEFILE


def _empty_cast_state() -> Dict[str, Any]:
    return {"active": False, "device": "", "target": "", "page_url": "", "started": 0}


def save_cast_state(d: Dict[str, Any], grace_until: float = 0.0) -> None:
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


def write_cast_notice(msg: str, code: int = 0, fatal: bool = False) -> None:
    """Tell the popup (via /status) about a problem with the running cast. fatal=False is a warning the
    popup shows while the cast keeps going (e.g. a codec the device profile says it can't decode, which
    may be wrong); fatal=True means the source failed and the popup stops the cast. Temporary channel:
    the session record (plan Phase 3) replaces this file."""
    try:
        with open(PROXY_ERR_FILE, "w", encoding="utf-8") as f:
            json.dump({"code": code or (410 if fatal else 0), "ts": time.time(), "msg": msg, "fatal": fatal}, f)
    except OSError:
        pass


def load_cast_state() -> Optional[Dict[str, Any]]:
    try:
        with open(STATEFILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def clear_cast_state() -> None:
    save_cast_state(_empty_cast_state())
    try:
        from ..core.session_record import clear_session   # utils sits below core
        clear_session()
    except Exception:
        pass
