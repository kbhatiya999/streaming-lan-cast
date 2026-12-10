"""Core typed models and dataclasses for streaming-lan-cast."""

from dataclasses import dataclass, field
import time
from typing import Any, Dict, List, Optional, Set

from .enums import SourceKind, TransportCapability, TransportProtocol, TransportState


@dataclass(slots=True)
class ActionResponse:
    """Uniform response object for remote transport and player actions."""
    ok: bool
    reason: Optional[str] = None
    error_detail: Optional[str] = None
    data: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"ok": self.ok}
        if self.reason is not None:
            d["reason"] = self.reason
        if self.error_detail is not None:
            d["error_detail"] = self.error_detail
        if self.data:
            d.update(self.data)
        return d


@dataclass(slots=True)
class PlaybackStatus:
    """Uniform telemetry report emitted by RemotePlayer."""
    state: TransportState = TransportState.IDLE
    current_time: float = 0.0
    duration: float = 0.0
    volume: float = 1.0
    is_muted: bool = False
    capabilities: Set[str] = field(default_factory=set)
    live_edge_drift: Optional[float] = None
    error_message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state.value if isinstance(self.state, TransportState) else str(self.state),
            "current_time": self.current_time,
            "duration": self.duration,
            "volume": self.volume,
            "is_muted": self.is_muted,
            "capabilities": sorted(list(self.capabilities)),
            "live_edge_drift": self.live_edge_drift,
            "error_message": self.error_message,
        }


@dataclass(slots=True)
class CastSessionState:
    """Thread-safe active session model for the control server."""
    url: str = ""
    device: str = ""
    name: str = ""
    title: str = ""
    quality: str = "best"
    kind: TransportProtocol = TransportProtocol.DLNA
    media_url: str = ""
    cast_uuid: Optional[str] = None
    cast_port: int = 8009
    cast_model: str = ""
    cast_name: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    alive: bool = False
    start_time: float = 0.0
    dvr_back: float = 0.0
    dvr_window: float = 0.0
    strategy: str = ""
    profile: str = ""         # the device profile the cast was started with (re-casts keep it)
    hold: bool = False
    auto_note: Dict[str, Any] = field(default_factory=dict)
    ladder: Dict[str, str] = field(default_factory=dict)
    duration: float = 0.0
    playlist_count: int = 1
    current_track: int = 0
    current_track_title: str = ""
    queue_mode: str = "playlist"
    playlist: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url,
            "device": self.device,
            "name": self.name,
            "title": self.title,
            "quality": self.quality,
            "kind": self.kind.value if isinstance(self.kind, TransportProtocol) else str(self.kind),
            "media_url": self.media_url,
            "strategy": self.strategy,
            "auto": self.auto_note,
            "hold": self.hold,
            "ladder": self.ladder,
            "duration": self.duration,
            "playlist_count": self.playlist_count,
            "current_track": self.current_track,
            "current_track_title": self.current_track_title,
            "queue_mode": self.queue_mode,
            "playlist": self.playlist,
            "cast": {
                "uuid": self.cast_uuid,
                "port": self.cast_port,
                "model": self.cast_model,
                "name": self.cast_name,
            } if self.kind == TransportProtocol.CAST else None,
            "alive": self.alive,
            "start_time": self.start_time,
        }

    def to_snap(self) -> Dict[str, Any]:
        """Returns the subset matching _CAST_SNAP_FIELDS for Chrome Extension status."""
        snap = {
            "url": self.url,
            "device": self.device,
            "name": self.name,
            "title": self.title,
            "quality": self.quality,
            "kind": self.kind.value if isinstance(self.kind, TransportProtocol) else str(self.kind),
            "strategy": self.strategy,
            "queue_mode": self.queue_mode,
        }
        if self.auto_note:
            snap["auto"] = self.auto_note
        if self.duration > 0.0 or self.playlist_count > 1 or self.playlist:
            snap["duration"] = self.duration
            snap["playlist_count"] = self.playlist_count
            snap["current_track"] = self.current_track
            snap["current_track_title"] = self.current_track_title
            snap["playlist"] = self.playlist
        return snap

    def reset(self) -> None:
        """Reset state back to empty idle state."""
        self.url = ""
        self.device = ""
        self.name = ""
        self.title = ""
        self.quality = "best"
        self.kind = TransportProtocol.DLNA
        self.media_url = ""
        self.cast_uuid = None
        self.cast_port = 8009
        self.cast_model = ""
        self.cast_name = ""
        self.headers.clear()
        self.alive = False
        self.start_time = 0.0
        self.dvr_back = 0.0
        self.dvr_window = 0.0
        self.strategy = ""
        self.hold = False
        self.auto_note = {}
        self.ladder = {}
        self.duration = 0.0
        self.playlist_count = 1
        self.current_track = 0
        self.current_track_title = ""
        self.queue_mode = "playlist"
        self.playlist = []
