"""Thread-safe active session and state manager for streaming-lan-cast control daemon."""

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..config import (
    _CAST_SNAP_FIELDS,
    PIDFILE,
)
from ..core.enums import SourceKind, TransportProtocol, TransportState
from ..core.models import ActionResponse, CastSessionState
from ..drivers.player import BaseRemotePlayer, NullPlayer
from ..utils import (
    clear_cast_state,
    kill_previous_proxy,
    load_cast_state,
    proxy_alive,
    save_cast_state,
)


class CastStateManager:
    """Thread-safe active session coordinator for the control daemon."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state = CastSessionState()
        self.active_player: BaseRemotePlayer = NullPlayer()
        self.last_error: Optional[ActionResponse] = None
        self.grace_until: float = 0.0
        self.stopping_until: float = 0.0
        self.epoch: int = 0
        self.rec_cache: Dict[str, Tuple[str, float]] = {}
        self.rec_by_page: Dict[str, str] = {}
        self.dvr_urls: List[str] = []
        self.dvr_told: bool = False

    def is_stopping(self) -> bool:
        """Returns True if a clean Stop operation is currently in flight."""
        return time.time() < self.stopping_until

    def is_alive(self) -> bool:
        """Returns True if the proxy process is running or within grace period."""
        return proxy_alive() or time.time() < self.grace_until

    def start_stopping(self, duration: float = 4.0) -> None:
        """Mark that a clean stop is in progress to prevent transient error reports."""
        with self._lock:
            self.stopping_until = time.time() + duration

    def set_grace(self, duration: float = 15.0) -> None:
        """Extend grace period so transient proxy restarts do not drop active state."""
        with self._lock:
            self.grace_until = time.time() + duration

    def bump_epoch(self) -> int:
        """Increment session epoch so stale background title workers know they are outdated."""
        with self._lock:
            self.epoch += 1
            return self.epoch

    def get_epoch(self) -> int:
        with self._lock:
            return self.epoch

    def get_snap(self) -> Tuple[bool, Dict[str, Any]]:
        """Returns (alive, snapshot_dict) adhering to _CAST_SNAP_FIELDS contract."""
        with self._lock:
            now = time.time()
            if now < self.stopping_until:
                # A clean Stop is in progress: report idle
                return False, {k: "" for k in _CAST_SNAP_FIELDS}

            alive = self.is_alive()
            # Orphan reconcile: a live proxy with no recorded target
            if alive and not self.state.url and now >= self.grace_until:
                kill_previous_proxy()
                try:
                    os.remove(PIDFILE)
                except OSError:
                    pass
                alive = False

            if not alive:
                self.state.reset()
                clear_cast_state()

            self.state.alive = alive
            return alive, self.state.to_snap()

    def update_session(
        self,
        url: str,
        device: str = "",
        name: str = "",
        title: str = "",
        quality: str = "best",
        kind: TransportProtocol = TransportProtocol.DLNA,
        media_url: str = "",
        cast_uuid: Optional[str] = None,
        cast_port: int = 8009,
        cast_model: str = "",
        cast_name: str = "",
        headers: Optional[Dict[str, str]] = None,
        grace: float = 15.0,
    ) -> None:
        """Update active session attributes and persist."""
        with self._lock:
            self.state.url = url
            self.state.device = device
            self.state.name = name
            self.state.title = title or url
            self.state.quality = quality
            self.state.kind = kind
            self.state.media_url = media_url
            self.state.cast_uuid = cast_uuid
            self.state.cast_port = cast_port
            self.state.cast_model = cast_model
            self.state.cast_name = cast_name
            self.state.headers = dict(headers or {})
            self.state.alive = True
            self.state.start_time = time.time()
            if grace > 0:
                self.grace_until = time.time() + grace
            save_cast_state(self.state.to_dict())

    def update_title(self, title: str, epoch: int) -> bool:
        """Update session title if epoch matches current session."""
        with self._lock:
            if epoch == self.epoch and self.state.url:
                self.state.title = title
                save_cast_state(self.state.to_dict())
                return True
            return False

    def set_player(self, player: BaseRemotePlayer) -> None:
        """Assign active remote player driver."""
        with self._lock:
            self.active_player = player

    def get_player(self) -> BaseRemotePlayer:
        """Retrieve active remote player driver (NullPlayer if none)."""
        with self._lock:
            return self.active_player

    def set_last_error(self, err: Optional[ActionResponse]) -> None:
        """Record the most recent transport error."""
        with self._lock:
            self.last_error = err

    def get_last_error(self) -> Optional[ActionResponse]:
        """Return the most recent transport error."""
        with self._lock:
            return self.last_error

    def reset(self) -> None:
        """Reset state back to empty idle state."""
        with self._lock:
            self.state.reset()
            self.active_player = NullPlayer()
            self.last_error = None
            self.dvr_urls.clear()
            self.dvr_told = False
            clear_cast_state()
