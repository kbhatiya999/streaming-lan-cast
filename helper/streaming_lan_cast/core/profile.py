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
    hls_separate_audio: bool = True            # False if the player can't pair separate TS audio/video renditions (AirScreen WebView MSE)
    needs_clean_url: bool = False              # True if receiver rejects URL queries (e.g. 4XVR Quest)
    can_dash: bool = True                      # Receiver supports MPEG-DASH manifests
    can_hls: bool = True                       # Receiver supports HLS playlists
    hls_vod: bool = False                      # True if the renderer plays on-demand HLS playlists (DLNA: vnd.apple.mpegurl)
    hls_fmp4: bool = False                     # True if the renderer parses fMP4 (#EXT-X-MAP) HLS playlists
    hls_prefer_ts: bool = False                # True if HLS is better sent as one continuous TS stream (hls-ts) than as a playlist
    direct_url: bool = True                    # True if the renderer can be handed the CDN URL directly
    file_fmp4: bool = True                     # True if receiver plays raw concatenated fMP4 files (Strategy C)
    max_height: int = 0                        # 0 = no cap; tallest rendition the receiver decodes (measured)
    live_low_latency: bool = True              # False if the receiver stalls riding close to a live edge (ll=1)
    range_slice_bytes: int = 1048576           # Preferred Range request slice size in bytes (1 MiB default)
    requires_segment_ranges: bool = False      # True if renderer requests segments via HTTP Range slices (e.g. 4XVR)
    hls_mime_type: str = "application/vnd.apple.mpegurl" # DLNA DIDL metadata MIME for HLS
    preferred_transport: Optional[str] = None  # "dlna" | "cast" | None (no preference)
    vcodecs: Set[str] = field(default_factory=lambda: {"avc"})    # video codec families: avc, hevc, av1, vp9
    acodecs: Set[str] = field(default_factory=lambda: {"aac"})    # audio: aac, opus, eac3, mp3
    quirks: Set[str] = field(default_factory=set)
    watch_policy: WatchPolicy = field(default_factory=lambda: WatchPolicy.STRICT_LIVE)


def low_latency_marks(caps, who: str) -> List[str]:
    """URL marks for a live stream the source suits to low-latency playback: ['ll=1'] (the receiver rides
    close to the edge with a shallow buffer), or [] when the device profile says the receiver stalls
    there and should keep its normal live buffer."""
    prof = getattr(caps, "profile", None)
    if prof is not None and not prof.live_low_latency:
        from ..utils import log
        log(f"{who}: low-latency live off for {prof.name} (profile); the receiver keeps a normal live buffer")
        return []
    return ["ll=1"]


class DeviceProfileRegistry:
    """Matches discovered endpoints against known profiles and provides capability intelligence."""

    _PROFILES: List[DeviceProfile] = [
        DeviceProfile(
            name="AirScreen Receiver",
            model_patterns=["AirScreen", "AirScreen.*", "AirScreen MediaRenderer"],
            hls_separate_audio=False,          # Android WebView MSE lacks MPEG-TS demuxer for separate audio/video
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            hls_fmp4=True,                     # ExoPlayer on DLNA plays fMP4
            direct_url=True,
            file_fmp4=True,
            preferred_transport="dlna",        # Native ExoPlayer on DLNA plays demuxed TS in ~6s
            vcodecs={"avc", "vp9"},
            acodecs={"aac"},
            max_height=720,                    # tested on Pixel Fold: 1080p H.264 High 4.0 (YouTube and Mux) -> Shaka 4032; 720p plays
            live_low_latency=False,            # Pixel Fold, YouTube live 720p: ll=1 -> 2-5 s buffer, 16 stalls/87 s; without -> 10-14 s, none after startup
            quirks={"NO_DEMUXED_TS_ON_WEBVIEW", "EXOPLAYER_ON_DLNA"}
        ),
        DeviceProfile(
            name="Oculus Quest (4XVR / VR Player)",
            model_patterns=["4XVR", "Quest.*", "Oculus.*"],
            hls_separate_audio=True,
            needs_clean_url=True,              # 4XVR rejects URLs with ?vod=1
            can_dash=False,
            can_hls=True,
            hls_vod=True,                      # Plays on-demand HLS playlists over DLNA (vnd.apple.mpegurl)
            hls_fmp4=False,                    # 4XVR parser chokes on fMP4 playlists (#EXT-X-MAP)
            hls_prefer_ts=True,                # 2026-11-07: proxied HLS (hanime AES-128; eporner, astalavr) sits PLAYING at 0:00 after 3 segments; the same content as one TS stream (hls-ts) plays
            direct_url=True,                   # Direct CDN handoff works for TS HLS
            file_fmp4=True,                    # Plays raw stitched fMP4 files flawlessly with seeking
            range_slice_bytes=1048576,         # Reads in 1 MiB Range slices
            requires_segment_ranges=True,      # Reads segments in 1 MiB slices
            preferred_transport="dlna",
            vcodecs={"avc", "hevc", "av1"},    # 4XVR plays AV1 (tested 2160p60 over DLNA)
            acodecs={"aac"},
            quirks={"REQUIRE_CLEAN_URL", "DLNA_HLS_VOD", "REQUIRES_BYTE_RANGES"},
            watch_policy=WatchPolicy.RELAXED_SEEKABLE,
        ),
        DeviceProfile(
            name="Chromecast Hardware",
            model_patterns=["Chromecast.*", "Google TV", "Nest Hub.*", "HiSmartTV.*"],
            hls_separate_audio=True,
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            hls_fmp4=True,                     # Cast receiver / Shaka player handles fMP4
            direct_url=True,
            file_fmp4=True,
            preferred_transport="cast",
            vcodecs={"avc", "vp9", "av1"},
            acodecs={"aac"},
            quirks=set()
        ),
        DeviceProfile(
            name="Samsung Tizen TV",
            model_patterns=["Tizen.*", "Samsung.*"],
            hls_separate_audio=True,
            needs_clean_url=True,
            can_dash=False,
            can_hls=True,
            preferred_transport="dlna",
            vcodecs={"avc"},
            acodecs={"aac"},
            quirks={"MAX_BUFFER_30S"}
        ),
        DeviceProfile(
            name="LG webOS TV",
            model_patterns=["webOS.*", "LG.*"],
            hls_separate_audio=True,
            needs_clean_url=True,
            can_dash=False,
            can_hls=True,
            preferred_transport="dlna",
            vcodecs={"avc"},
            acodecs={"aac"},
            quirks={"STRICT_CORS"}
        ),
        DeviceProfile(
            name="Sony Bravia TV",
            model_patterns=["Sony.*", "BRAVIA.*"],
            hls_separate_audio=True,
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            hls_vod=True,
            preferred_transport="dlna",
            vcodecs={"avc", "vp9"},
            acodecs={"aac"},
            quirks=set(),
        ),
        DeviceProfile(
            name="VLC Media Player",
            model_patterns=["VLC.*"],
            hls_separate_audio=True,
            needs_clean_url=False,
            can_dash=True,
            can_hls=True,
            hls_vod=True,
            hls_fmp4=True,
            direct_url=True,
            file_fmp4=True,
            preferred_transport="dlna",
            vcodecs={"avc", "hevc", "vp9", "av1"},
            acodecs={"aac"},
            quirks=set(),
        ),
    ]

    _DEFAULT = DeviceProfile(
        name="Generic Media Receiver",
        model_patterns=[],
        hls_separate_audio=True,
        needs_clean_url=False,
        can_dash=True,
        can_hls=True,
        preferred_transport=None,
        vcodecs={"avc"},
        acodecs={"aac"}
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
