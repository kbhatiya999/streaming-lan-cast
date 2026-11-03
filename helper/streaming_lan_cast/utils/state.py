"""Legacy state file persistence for streaming-lan-cast."""

import json
import os
import time
from typing import Any, Dict

from ..config import STATEFILE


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


def load_cast_state() -> Optional[Dict[str, Any]]:
    try:
        with open(STATEFILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def clear_cast_state() -> None:
    save_cast_state(_empty_cast_state())
