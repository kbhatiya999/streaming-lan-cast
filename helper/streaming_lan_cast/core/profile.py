"""Device Profiles and Quirks Registry for streaming-lan-cast.

Decouples physical device intelligence (hardware capabilities, software quirks,
and display limitations) from network transport protocols (Google Cast vs DLNA).
"""

import re
from dataclasses import dataclass, field
from typing import List, Optional, Set

from ..utils import log


@dataclass
class DeviceProfile:
    """Represents known hardware/software quirks and capabilities of a physical receiver."""
    name: str
    model_patterns: List[str]                  # Substring or regex patterns
    supports_demuxed_ts: bool = True           # False if Chromium MSE cannot parse separate TS tracks (e.g. AirScreen)
    needs_clean_url: bool = False              # True if receiver rejects URL queries (e.g. 4XVR Quest)
    can_dash: bool = True                      # Receiver supports MPEG-DASH manifests
    can_hls: bool = True                       # Receiver supports HLS playlists
    preferred_transport: Optional[str] = None  # "dlna" | "cast" | None (no preference)
    supported_codecs: Set[str] = field(default_factory=lambda: {"avc", "aac"})
    quirks: Set[str] = field(default_factory=set)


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
            preferred_transport="dlna",
            supported_codecs={"avc", "aac", "hevc"},
            quirks={"REQUIRE_CLEAN_URL"}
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
    def resolve(cls, model: str = "", name: str = "") -> DeviceProfile:
        """Finds the best matching profile for a given device model and name."""
        haystack = f"{model or ''} {name or ''}".strip().lower()
        if not haystack:
            return cls._DEFAULT

        for profile in cls._PROFILES:
            for pattern in profile.model_patterns:
                try:
                    if re.search(pattern.lower(), haystack):
                        return profile
                except re.error:
                    if pattern.lower() in haystack:
                        return profile

        return cls._DEFAULT
