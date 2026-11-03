"""Device Profiles and Quirks Registry for streaming-lan-cast.

Decouples physical device intelligence (hardware capabilities, software quirks,
and display limitations) from network transport protocols (Google Cast vs DLNA).
"""

import re
from dataclasses import dataclass, field
from typing import ClassVar, List, Optional, Set, Tuple


@dataclass(slots=True, frozen=True)
class WatchPolicy:
    """Policy governing state tracking and dropout patience in playback monitor loops."""
    active_states: Tuple[str, ...]
    dropout_patience_seconds: float = 6.0
    allow_external_pause: bool = False

    STRICT_LIVE: ClassVar["WatchPolicy"]
    RELAXED_SEEKABLE: ClassVar["WatchPolicy"]


WatchPolicy.STRICT_LIVE = WatchPolicy(
    active_states=("PLAYING", "TRANSITIONING"),
    dropout_patience_seconds=6.0,
    allow_external_pause=False,
)

WatchPolicy.RELAXED_SEEKABLE = WatchPolicy(
    active_states=("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"),
    dropout_patience_seconds=16.0,
    allow_external_pause=True,
)


@dataclass
class DeviceProfile:
    """Represents known hardware/software quirks and capabilities of a physical receiver."""
    name: str
    model_patterns: List[str]                  # Substring or regex patterns
    supports_demuxed_ts: bool = True           # False if Chromium MSE cannot parse separate TS tracks (e.g. AirScreen)
    needs_clean_url: bool = False              # True if receiver rejects URL queries (e.g. 4XVR Quest)
    can_dash: bool = True                      # Receiver supports MPEG-DASH manifests
    can_hls: bool = True                       # Receiver supports HLS playlists
    can_dlna_hls_vod: bool = False             # True if DLNA renderer plays on-demand HLS playlists natively
    requires_segment_ranges: bool = False      # True if renderer requests segments via HTTP Range slices (e.g. 4XVR)
    hls_mime_type: str = "application/vnd.apple.mpegurl" # DLNA DIDL metadata MIME for HLS
    preferred_transport: Optional[str] = None  # "dlna" | "cast" | None (no preference)
    supported_codecs: Set[str] = field(default_factory=lambda: {"avc", "aac"})
    quirks: Set[str] = field(default_factory=set)
    watch_policy: WatchPolicy = field(default_factory=lambda: WatchPolicy.STRICT_LIVE)


class DeviceProfileRegistry:
    """Matches discovered endpoints against known profiles and provides capability intelligence."""

    _PROFILES: List[DeviceProfile] = [
        DeviceProfile(
            name="AirScreen Receiver",
            model_patterns=["AirScreen", "AirScreen.*", "AirScreen MediaRenderer"],
            supports_demuxed_ts=False,         # Android WebView MSE lacks MPEG-TS demuxer for separate audio/video
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            preferred_transport="dlna",        # Native ExoPlayer on DLNA plays demuxed TS in ~6s
            supported_codecs={"avc", "aac", "vp9"},
            quirks={"NO_DEMUXED_TS_ON_WEBVIEW", "EXOPLAYER_ON_DLNA"}
        ),
        DeviceProfile(
            name="Oculus Quest (4XVR / VR Player)",
            model_patterns=["4XVR", "Quest.*", "Oculus.*"],
            supports_demuxed_ts=True,
            needs_clean_url=True,              # 4XVR rejects URLs with ?vod=1
            can_dash=False,
            can_hls=True,
            can_dlna_hls_vod=True,             # Plays on-demand HLS playlists over DLNA (vnd.apple.mpegurl)
            requires_segment_ranges=True,      # Reads segments in 1 MiB slices
            preferred_transport="dlna",
            supported_codecs={"avc", "h264", "aac", "hevc"},  # No AV1 decoder hardware on Quest 2
            quirks={"REQUIRE_CLEAN_URL", "DLNA_HLS_VOD", "REQUIRES_BYTE_RANGES"},
            watch_policy=WatchPolicy.RELAXED_SEEKABLE,
        ),
        DeviceProfile(
            name="Chromecast Hardware",
            model_patterns=["Chromecast.*", "Google TV", "Nest Hub.*", "HiSmartTV.*"],
            supports_demuxed_ts=True,
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            preferred_transport="cast",
            supported_codecs={"avc", "aac", "vp9", "av1"},
            quirks=set()
        ),
        DeviceProfile(
            name="Samsung Tizen TV",
            model_patterns=["Tizen.*", "Samsung.*"],
            supports_demuxed_ts=True,
            needs_clean_url=True,
            can_dash=False,
            can_hls=True,
            preferred_transport="dlna",
            supported_codecs={"avc", "aac"},
            quirks={"MAX_BUFFER_30S"}
        ),
        DeviceProfile(
            name="LG webOS TV",
            model_patterns=["webOS.*", "LG.*"],
            supports_demuxed_ts=True,
            needs_clean_url=True,
            can_dash=False,
            can_hls=True,
            preferred_transport="dlna",
            supported_codecs={"avc", "aac"},
            quirks={"STRICT_CORS"}
        ),
        DeviceProfile(
            name="Sony Bravia TV",
            model_patterns=["Sony.*", "BRAVIA.*"],
            supports_demuxed_ts=True,
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            can_dlna_hls_vod=True,
            preferred_transport="dlna",
            supported_codecs={"avc", "aac", "vp9"},
            quirks=set(),
        ),
        DeviceProfile(
            name="VLC Media Player",
            model_patterns=["VLC.*"],
            supports_demuxed_ts=True,
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            can_dlna_hls_vod=True,
            preferred_transport="dlna",
            supported_codecs={"avc", "aac", "hevc", "vp9", "av1"},
            quirks=set(),
        ),
    ]

    _DEFAULT = DeviceProfile(
        name="Generic Media Receiver",
        model_patterns=[],
        supports_demuxed_ts=True,
        needs_clean_url=False,
        can_dash=True,
        can_hls=True,
        preferred_transport=None,
        supported_codecs={"avc", "aac"}
    )

    @classmethod
    def list_profiles(cls) -> List[str]:
        """Returns sorted list of all available profile names."""
        names = [p.name for p in cls._PROFILES]
        if cls._DEFAULT.name not in names:
            names.append(cls._DEFAULT.name)
        return names

    @classmethod
    def get(cls, name: str) -> DeviceProfile:
        """Finds a profile by exact name, case-insensitive match, or fuzzy resolution."""
        name_clean = (name or "").strip()
        if not name_clean:
            return cls._DEFAULT
        name_lower = name_clean.lower()
        for p in cls._PROFILES:
            if p.name.lower() == name_lower:
                return p
        if cls._DEFAULT.name.lower() == name_lower:
            return cls._DEFAULT
        return cls.resolve(name=name_clean)

    @classmethod
    def resolve(cls, model: str = "", name: str = "") -> DeviceProfile:
        """Finds the best matching profile for a given device model and name."""
        haystack = f"{model or ''} {name or ''}".strip().lower()
        if not haystack:
            return cls._DEFAULT

        for profile in cls._PROFILES:
            if profile.name.lower() in haystack or haystack in profile.name.lower():
                return profile
            for pattern in profile.model_patterns:
                try:
                    if re.search(pattern.lower(), haystack):
                        return profile
                except re.error:
                    if pattern.lower() in haystack:
                        return profile

        return cls._DEFAULT
