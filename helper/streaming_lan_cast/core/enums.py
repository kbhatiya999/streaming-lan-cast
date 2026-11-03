"""Core enumerations for streaming-lan-cast."""

from enum import Enum


class SourceKind(str, Enum):
    """Media source classification."""
    LIVE = "live"
    VOD = "vod"
    CLIP = "clip"
    UNKNOWN = "unknown"

    @classmethod
    def from_str(cls, val: str) -> "SourceKind":
        if not val:
            return cls.UNKNOWN
        clean = val.strip().lower()
        for member in cls:
            if member.value == clean:
                return member
        return cls.UNKNOWN


class TransportProtocol(str, Enum):
    """Underlying physical streaming protocol."""
    CAST = "cast"
    DLNA = "dlna"

    @classmethod
    def from_str(cls, val: str) -> "TransportProtocol":
        clean = (val or "").strip().lower()
        if clean == "cast":
            return cls.CAST
        return cls.DLNA


class TransportState(str, Enum):
    """Standardized media playback state."""
    IDLE = "IDLE"
    BUFFERING = "BUFFERING"
    PLAYING = "PLAYING"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"
    ERROR = "ERROR"


class TransportCapability(str, Enum):
    """Granular player feature advertising."""
    PLAY_PAUSE = "PLAY_PAUSE"
    SEEK = "SEEK"
    SET_VOLUME = "SET_VOLUME"
    MUTE = "MUTE"
    PLAYBACK_RATE = "PLAYBACK_RATE"
    SUBTITLE_TRACKS = "SUBTITLE_TRACKS"


class QuirkFlag(str, Enum):
    """Hardware receiver quirks."""
    NO_DEMUXED_TS = "NO_DEMUXED_TS"          # AirScreen Android Chromium WebView MSE demuxer limit
    REQUIRE_CLEAN_URL = "REQUIRE_CLEAN_URL"  # Quest 2 4XVR query parameter rejection
    MOOV_MUST_BE_FIRST = "MOOV_MUST_BE_FIRST"
    STRICT_CORS = "STRICT_CORS"
