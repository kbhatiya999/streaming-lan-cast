"""The running cast's record: what the worker actually serves, for the control server and the popup.

The worker writes it once its delivery is up (engine.prepare_media_server) and updates it when that
changes (a live cast moved into its replay window); the launcher clears it when a new cast starts. It
replaces the per-fact marker files (seekable, nolive, strategy) that each needed its own writer and
reader, one of which was lost in a refactor and took the popup's seek bar with it.

Fields: pid, started, adapter, strategy, timeline (vod|live|event|unknown), seek (vod|window|none),
window_s, duration, rendition (label), rendition_id, pinned (strategy asked for), forced (an explicit
quality the device profile rejects), source (one-line description), result, evidence, metrics.
"""

import json
import os
import time
from typing import Any, Dict, Optional, Tuple

from ..config import FAILED_CAST_FILE, LAST_CAST_FILE, SESSION_FILE


def _format_mm_ss(secs: float) -> str:
    s = int(round(secs))
    m = s // 60
    sec = s % 60
    if m >= 60:
        h = m // 60
        m = m % 60
        return f"{h:02d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


class OutcomeClassifier:
    """Classifies cast attempt outcomes based on receiver telemetry and proxy metrics.

    Thresholds:
    - playing: position advanced >= 10s of media while state is playing.
    - stalled: playing/buffering but the position frozen >= 30s, or buffering >= 45s before first play.
    - failed: receiver error (e.g. Shaka 4032), DLNA error state, worker exits before playing, or no strategy accepts.
    - stopped: /stop or user stopped it on the TV after it was playing.
    - unknown: blind strategy (direct-url on DLNA) with no position reports.
    """

    def __init__(self, is_blind: bool = False, load_time: Optional[float] = None):
        self.is_blind = is_blind
        self.load_t0 = load_time if load_time is not None else time.monotonic()
        self.first_play_s: Optional[float] = None
        self.last_t: float = 0.0
        self.last_t_at: float = 0.0       # when the position last changed (wall clock)
        self.t_max: float = 0.0
        self.duration: float = 0.0       # what the renderer reports (DLNA TrackDuration), for the popup's seek bar
        self.t_min_playing: Optional[float] = None
        self.media_played: float = 0.0
        self.stalls: int = 0
        self.bytes_served: int = 0
        self.error: str = ""
        self.was_playing: bool = False
        self.frozen_t0: Optional[float] = None
        self.buffer_start_t0: Optional[float] = None
        self.current_result: str = "starting"
        self.current_evidence: str = "loading media..."

    def update(
        self,
        state: str,
        t: float = 0.0,
        stalls: int = 0,
        bytes_served: int = 0,
        error: str = "",
        now: Optional[float] = None,
    ) -> Tuple[str, str, Dict[str, Any]]:
        cur_now = now if now is not None else time.monotonic()
        st_lower = (state or "").lower()
        self.bytes_served = max(self.bytes_served, bytes_served)
        self.stalls = max(self.stalls, stalls)
        if error and not error.startswith("loading:"):
            self.error = error

        if self.error:
            self.current_result = "failed"
            self.current_evidence = f"receiver error: {self.error}"
            return self.current_result, self.current_evidence, self.metrics()

        if self.is_blind:
            self.current_result = "unknown"
            mb = self.bytes_served / 1048576
            self.current_evidence = f"blind playback, {mb:.1f} MB served"
            return self.current_result, self.current_evidence, self.metrics()

        if st_lower == "playing":
            if self.first_play_s is None:
                self.first_play_s = max(0.1, round(cur_now - self.load_t0, 1))
                self.last_t = t
                self.last_t_at = cur_now
                self.t_min_playing = t
            else:
                delta = t - self.last_t
                # Count an advance no larger than the wall time it took (+25% and 5 s of slack): a
                # renderer read every 30 s (DLNA) advances ~30 s per read; a bigger jump is a seek.
                plausible = max(15.0, (cur_now - self.last_t_at) * 1.25 + 5.0)
                if delta != 0:
                    self.last_t_at = cur_now
                if 0 < delta <= plausible:
                    self.media_played += delta
                    self.frozen_t0 = None
                elif delta > plausible:
                    # A larger jump is a forward seek: move baseline without adding jump
                    self.frozen_t0 = None
                elif delta < 0:
                    # Backward seek: move baseline without adding negative
                    self.frozen_t0 = None
                elif delta == 0 and self.was_playing:
                    if self.frozen_t0 is None:
                        self.frozen_t0 = cur_now
                self.last_t = t

            self.t_max = max(self.t_max, t)
            self.buffer_start_t0 = None

            advance = self.media_played
            if advance >= 10.0:
                self.was_playing = True
                self.current_result = "playing"
                mb = self.bytes_served / 1048576
                self.current_evidence = f"playing at {_format_mm_ss(t)}, {mb:.1f} MB served"
            elif not self.was_playing:
                self.current_result = "starting"
                self.current_evidence = f"playback starting at {_format_mm_ss(t)}"

        elif st_lower in ("buffering", "transitioning"):
            if self.was_playing:
                if self.frozen_t0 is None:
                    self.frozen_t0 = cur_now
            else:
                if self.buffer_start_t0 is None:
                    self.buffer_start_t0 = cur_now
                elif (cur_now - self.buffer_start_t0) >= 45.0:
                    self.current_result = "stalled"
                    self.current_evidence = f"buffering for {int(cur_now - self.buffer_start_t0)}s before first play"

        if self.frozen_t0 is not None and (cur_now - self.frozen_t0) >= 30.0:
            self.current_result = "stalled"
            self.current_evidence = f"position frozen at {_format_mm_ss(self.last_t)} for {int(cur_now - self.frozen_t0)}s"

        return self.current_result, self.current_evidence, self.metrics()

    def finalize(self, user_stopped: bool = False, stopped_after_playing: bool = False) -> Tuple[str, str, Dict[str, Any]]:
        mb = self.bytes_served / 1048576
        if self.is_blind:
            self.current_result = "unknown"
            self.current_evidence = f"blind playback, {mb:.1f} MB served"
        elif self.error:
            self.current_result = "failed"
            self.current_evidence = f"receiver error: {self.error}"
        elif self.current_result == "stalled":
            pass
        elif user_stopped or stopped_after_playing or self.was_playing:
            self.current_result = "stopped"
            adv = max(self.media_played, self.t_max)
            self.current_evidence = f"stopped after {int(adv)}s, {mb:.1f} MB served"
        else:
            self.current_result = "failed"
            self.current_evidence = "exited before playback started"
        return self.current_result, self.current_evidence, self.metrics()

    def metrics(self) -> Dict[str, Any]:
        return {
            "t": round(self.last_t, 2),
            "t_max": round(self.t_max, 2),
            "stalls": self.stalls,
            "bytes_served": self.bytes_served,
            "first_play_s": self.first_play_s,
            "error": self.error,
            "dur": round(self.duration, 1),
        }


def write_session(**fields: Any) -> None:
    """Merge fields into the record (atomically: the control server may be reading it)."""
    rec = read_session() or {}
    if "pid" in fields and rec.get("pid") not in (None, fields["pid"]):
        rec = {}                     # a record left by another worker describes another cast
    rec.update(fields)
    rec.setdefault("started", time.time())
    tmp = f"{SESSION_FILE}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, default=str)
        os.replace(tmp, SESSION_FILE)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def read_session() -> Optional[Dict[str, Any]]:
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def clear_session() -> None:
    try:
        os.remove(SESSION_FILE)
    except OSError:
        pass


def save_last_cast(data: Dict[str, Any]) -> None:
    """Persist parameters of the last cast attempt for inspection and direct retry."""
    try:
        tmp = f"{LAST_CAST_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, LAST_CAST_FILE)
    except Exception:
        pass


def load_last_cast() -> Optional[Dict[str, Any]]:
    """Load stored parameters from the last cast attempt."""
    try:
        if os.path.exists(LAST_CAST_FILE):
            with open(LAST_CAST_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def save_failed_cast(data: Dict[str, Any], reason: str = "", error: str = "") -> None:
    """Record a failed cast attempt so it can be retried directly via CLI or API."""
    try:
        payload = dict(data)
        payload["status"] = "failed"
        payload["failed_at"] = time.time()
        payload["failed_at_iso"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if reason:
            payload["reason"] = str(reason)
        if error:
            payload["error"] = str(error)
        payload["reproduce_cmd"] = "python3 .agents/skills/streaming-lan-cast/scripts/test-cast.py --last-failed"
        tmp = f"{FAILED_CAST_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, FAILED_CAST_FILE)
    except Exception:
        pass


def load_failed_cast() -> Optional[Dict[str, Any]]:
    """Load stored parameters from the last failed cast attempt."""
    try:
        if os.path.exists(FAILED_CAST_FILE):
            with open(FAILED_CAST_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None
