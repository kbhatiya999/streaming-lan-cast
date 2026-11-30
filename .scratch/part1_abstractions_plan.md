# Part 1: High-Value Architectural Abstractions Plan

This document outlines the detailed design, interface specifications, and migration path for four incremental abstractions designed to cleanly integrate into the existing `streaming_lan_cast` package.

---

## 1. `DeviceProfile` & `DeviceProfileRegistry` (Device Intelligence)

### The Problem
Currently, capabilities are tightly bound to the transport driver (`CastDriver` vs. `DlnaDriver` in `cli.py`). However, real-world devices have quirks that cross protocol boundaries:
* **AirScreen**: Implements Google Cast using an Android `WebView`. Its Chromium MSE implementation lacks demuxers for elementary MPEG-2 TS audio/video streams, freezing playback at time `0`. Yet its DLNA endpoint routes directly to native Android C++ `ExoPlayer`, which plays demuxed TS flawlessly in 6 seconds.
* **Oculus Quest 2 (4XVR)**: Requires clean `.m3u8` URLs without query strings (`needs_clean_url=True`), but supports high-bitrate HEVC/AVC.
* **Samsung Tizen / LG webOS**: Stricter buffer size limits, specific audio codec requirements (e.g. requiring AAC re-encoding).
* **Dual-Protocol Devices**: A single TV (e.g. `192.168.50.177`) advertising both Google Cast and DLNA DMR is treated as two unrelated devices in discovery and UI.

### Proposed Design
Decouple device quirks from the transport layer into a centralized registry.

```python
from dataclasses import dataclass, field
from typing import Set, Optional, Dict, List

@dataclass
class DeviceProfile:
    """Represents known hardware/software quirks and capabilities of a physical receiver."""
    name: str
    model_patterns: List[str]                  # Regex / substring matches (e.g. ["AirScreen", "Quest.*"])
    supported_codecs: Set[str] = field(default_factory=lambda: {"avc", "aac"})
    supported_containers: Set[str] = field(default_factory=lambda: {"mp4", "hls"})
    quirks: Set[str] = field(default_factory=set)
    preferred_transport: Optional[str] = None  # "cast" or "dlna"

    # Known Quirk Flags:
    # "NO_DEMUXED_TS"      -> Chromium MSE cannot parse separate TS video/audio tracks
    # "REQUIRE_CLEAN_URL"  -> Cannot accept URL query parameters on .m3u8
    # "MOOV_MUST_BE_FIRST" -> Rejects progressive MP4 if moov is after mdat
    # "STRICT_CORS"        -> Requires specific wildcard origin reflections

class DeviceProfileRegistry:
    """Matches discovered endpoints against known profiles and provides capability intelligence."""
    
    _PROFILES: List[DeviceProfile] = [
        DeviceProfile(
            name="AirScreen Receiver",
            model_patterns=["AirScreen", "AirScreen.*"],
            supported_codecs={"avc", "aac", "vp9"},
            supported_containers={"mp4", "webm", "hls"},
            quirks={"NO_DEMUXED_TS"},
            preferred_transport="dlna"  # Prefer native ExoPlayer over WebView Cast
        ),
        DeviceProfile(
            name="Oculus Quest (4XVR / VR Player)",
            model_patterns=["4XVR", "Quest.*", "Oculus.*"],
            supported_codecs={"avc", "aac", "hevc"},
            supported_containers={"mp4", "hls"},
            quirks={"REQUIRE_CLEAN_URL"},
            preferred_transport="dlna"
        ),
        DeviceProfile(
            name="Chromecast Ultra / with Google TV",
            model_patterns=["Chromecast.*", "Google TV", "Nest Hub.*"],
            supported_codecs={"avc", "aac", "vp9", "av1"},
            supported_containers={"mp4", "webm", "hls", "dash"},
            quirks=set(),
            preferred_transport="cast"
        ),
    ]

    @classmethod
    def resolve(cls, model: str, name: str = "") -> DeviceProfile:
        model_str = (model or "") + " " + (name or "")
        for profile in cls._PROFILES:
            for pattern in profile.model_patterns:
                if pattern.lower() in model_str.lower():
                    return profile
        # Generic Default Profile
        return DeviceProfile(
            name="Generic Media Receiver",
            model_patterns=[],
            supported_codecs={"avc", "aac"},
            supported_containers={"mp4", "hls"},
            quirks=set()
        )
```

---

## 2. `MediaPipeline` (Process & Stream Lifecycle Abstraction)

### The Problem
Subprocesses (`ffmpeg`, `yt-dlp`, `streamlink`) and temporary disk directories are managed imperatively in various adapters. Cleanup requires manual tracking of `Popen` handles, `_PDEATHSIG` definitions, log file descriptors, and temporary folder trees.

### Proposed Design
A declarative pipeline that encapsulates process supervision, buffer health, and cleanup.

```python
import subprocess
from typing import List, Callable, Optional

class MediaPipeline:
    """Encapsulates a chain of streaming processes, intermediate buffers, and temp resources."""
    
    def __init__(self, name: str):
        self.name = name
        self.processes: List[subprocess.Popen] = []
        self.cleanups: List[Callable[[], None]] = []
        self.is_running = False

    def spawn(self, cmd: List[str], stdin=None, stdout=None, stderr=None) -> subprocess.Popen:
        """Launches a supervised subprocess linked to this pipeline."""
        p = subprocess.Popen(cmd, stdin=stdin, stdout=stdout, stderr=stderr)
        self.processes.append(p)
        return p

    def add_cleanup(self, fn: Callable[[], None]):
        self.cleanups.append(fn)

    def stop(self):
        """Terminates all child processes gracefully with SIGTERM, escalating to SIGKILL."""
        for p in self.processes:
            if p and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=1.5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        for fn in self.cleanups:
            try:
                fn()
            except Exception:
                pass
        self.is_running = False
```

---

## 3. `ManifestRewriter` (Declarative AST Manifest Engine)

### The Problem
In `servers/hls_proxy.py`, manifest rewriting is performed using complex regular expressions and string replacements across 1,500+ lines. It handles base URL absolutizing, segment proxy path injection, subtitle track injection, and codec filtering. Because it manipulates raw text lines, signed query parameters with URL-encoded characters (like base64 `+` turning into spaces) can corrupt signatures.

### Proposed Design
An AST (Abstract Syntax Tree) model for HLS (`#EXTINF`, `#EXT-X-STREAM-INF`, `#EXT-X-MEDIA`, etc.) and DASH (`<MPD>`, `<AdaptationSet>`, `<Representation>`):

```python
from dataclasses import dataclass
from typing import List, Dict, Optional

@dataclass
class HlsSegment:
    duration: float
    uri: str
    title: str = ""
    byte_range: Optional[str] = None
    tags: List[str] = field(default_factory=list)

@dataclass
class HlsVariant:
    bandwidth: int
    resolution: Optional[str]
    codecs: Optional[str]
    uri: str
    audio_group: Optional[str] = None

class ManifestAST:
    """Structured, declarative representation of an HLS/DASH presentation."""
    
    def __init__(self, is_master: bool = False):
        self.is_master = is_master
        self.variants: List[HlsVariant] = []
        self.segments: List[HlsSegment] = []
        self.headers: Dict[str, str] = {}
        self.target_duration: int = 4
        self.media_sequence: int = 0
        self.is_endlist: bool = False

    @classmethod
    def parse(cls, text: str, base_url: str) -> "ManifestAST":
        """Parses raw playlist text into a queryable AST."""
        ...

    def rewrite_segment_uris(self, transform_fn: Callable[[str], str]):
        """Applies proxy transformations to segment and key URIs cleanly."""
        for seg in self.segments:
            seg.uri = transform_fn(seg.uri)

    def filter_codecs(self, allowed_codecs: Set[str]):
        """Filters variant streams based on device capabilities."""
        if self.is_master:
            self.variants = [v for v in self.variants if not v.codecs or any(c in v.codecs for c in allowed_codecs)]

    def serialize(self) -> str:
        """Renders the AST back to standard compliant HLS string."""
        ...
```

---

## 4. `RemotePlayer` (Remote Playback Control & Capability Model)

### The Problem
Transport commands (Play, Pause, Seek, Stop, Volume) and playback telemetry are handled completely differently between drivers:
* **Google Cast**: Sends JSON messages over `urn:x-cast:com.google.cast.media` and custom namespace `urn:x-cast:slc`. Supports speed controls and multiple text/audio tracks.
* **DLNA**: Sends SOAP XML envelopes (`AVTransport:1` and `RenderingControl:1`). Most renderers do not support variable playback rates or dynamic track switching.

Previously proposed monolithic "Unified Controller" abstractions risked becoming overloaded catch-alls that force artificial parity across inherently asymmetric protocols.

### Proposed Design
Standard `RemotePlayer` driver abstraction (`CastPlayer` & `DlnaPlayer` in `drivers/player.py`) mirroring standard media player abstractions (like HTML5 `<video>`, Android `TransportControls`, and MPRIS). Each player advertises an explicit capability set (`TransportCapability`), non-throwing safe degradation for unsupported features, and standard status telemetry:

```python
from enum import Enum, auto
from dataclasses import dataclass, field
from typing import Set, Optional

class TransportState(Enum):
    IDLE = "IDLE"
    BUFFERING = "BUFFERING"
    PLAYING = "PLAYING"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"
    ERROR = "ERROR"

class TransportCapability(Enum):
    PLAY_PAUSE = auto()
    SEEK = auto()
    SET_VOLUME = auto()
    MUTE = auto()
    PLAYBACK_RATE = auto()
    SUBTITLE_TRACKS = auto()

@dataclass
class ActionResponse:
    ok: bool
    reason: Optional[str] = None  # e.g., "UNSUPPORTED", "DISCONNECTED"

@dataclass
class PlaybackStatus:
    state: TransportState
    current_time: float
    duration: float
    volume: float
    is_muted: bool
    capabilities: Set[str] = field(default_factory=set)
    live_edge_drift: Optional[float] = None
    error_message: Optional[str] = None

class BaseRemotePlayer:
    """Base class for controlling remote playback screens."""

    @property
    def capabilities(self) -> Set[TransportCapability]:
        return set()

    def play(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="UNSUPPORTED")

    def pause(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="UNSUPPORTED")

    def seek(self, position_seconds: float) -> ActionResponse:
        return ActionResponse(ok=False, reason="UNSUPPORTED")

    def stop(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="UNSUPPORTED")

    def set_volume(self, level: float) -> ActionResponse:
        return ActionResponse(ok=False, reason="UNSUPPORTED")

    def set_playback_rate(self, rate: float) -> ActionResponse:
        return ActionResponse(ok=False, reason="UNSUPPORTED")

    def get_status(self) -> PlaybackStatus:
        raise NotImplementedError
```

---

## Migration Path

1. **Step 1**: Implement `DeviceProfileRegistry` in `core/profile.py` and pass `profile` into `DeviceCaps`. This immediately enables smart resolution for dual-protocol devices like AirScreen.
2. **Step 2**: Adopt `MediaPipeline` in `adapters/youtube.py` and `adapters/generic_file.py` to standardize ffmpeg and yt-dlp lifecycle management.
3. **Step 3**: Introduce `RemotePlayer` (`CastPlayer` & `DlnaPlayer`) in `drivers/player.py` to provide uniform telemetry and capability flags to the Chrome extension control server.
4. **Step 4**: Progressively replace regex rewriting in `servers/hls_proxy.py` with `ManifestAST`.
