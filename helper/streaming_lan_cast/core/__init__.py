"""Core engine and session management for streaming-lan-cast."""

from .enums import (
    QuirkFlag,
    SourceKind,
    TransportCapability,
    TransportProtocol,
    TransportState,
)
from .logging import (
    BinaryStderrClassifier,
    ChromecastNoiseFilter,
    LogManager,
    RateLimitFilter,
)
from .models import (
    ActionResponse,
    CastSessionState,
    PlaybackStatus,
)
from .pacer import NullPacer, Pacer, PacerBase, PlaybackClock
from .pipeline import MediaPipeline
from .playlist import AppendedPlaylist, PlaylistItem, PlaylistSegment
from .platform import (
    BasePlatformHandler,
    PLATFORM,
    get_platform_handler,
)
from .profile import DeviceProfile, DeviceProfileRegistry, WatchPolicy
from .session import DeviceCaps, MediaSession
from .source import Auth, Rendition, Source, Timeline

# Core platform, session, models, and logging
__all__ = [
    "Auth",
    "Rendition",
    "Source",
    "Timeline",
    "ActionResponse",
    "AppendedPlaylist",
    "BasePlatformHandler",
    "BinaryStderrClassifier",
    "CastSessionState",
    "ChromecastNoiseFilter",
    "DeviceCaps",
    "DeviceProfile",
    "DeviceProfileRegistry",
    "LogManager",
    "MediaPipeline",
    "MediaSession",
    "NullPacer",
    "PLATFORM",
    "Pacer",
    "PacerBase",
    "PlaybackClock",
    "PlaybackStatus",
    "PlaylistItem",
    "PlaylistSegment",
    "QuirkFlag",
    "RateLimitFilter",
    "SourceKind",
    "TransportCapability",
    "TransportProtocol",
    "TransportState",
    "WatchPolicy",
    "get_platform_handler",
]
