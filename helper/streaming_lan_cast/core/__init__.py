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
from .pipeline import MediaPipeline
from .platform import (
    BasePlatformHandler,
    PLATFORM,
    get_platform_handler,
)
from .profile import DeviceProfile, DeviceProfileRegistry, WatchPolicy
from .session import DeviceCaps, MediaSession

# Core platform, session, models, and logging
__all__ = [
    "ActionResponse",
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
    "PLATFORM",
    "PlaybackStatus",
    "QuirkFlag",
    "RateLimitFilter",
    "SourceKind",
    "TransportCapability",
    "TransportProtocol",
    "TransportState",
    "WatchPolicy",
    "get_platform_handler",
]
