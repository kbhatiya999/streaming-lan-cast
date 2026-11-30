# Master Consolidated Architecture & Implementation Plan

**Branch:** `refactor/unified-media-engine`  
**Date:** 2026-11-03  
**Status:** Living Master Specification & Roadmap

---

## 1. Executive Summary & Core Architectural Truths

This document is the authoritative synthesis of all design plans, debugging discoveries, and active roadmaps for `streaming-lan-cast`. It consolidates the architectural foundations established during the engine refactor, documents the components already implemented and hardened, and details the active blueprints for media delivery, site extraction, device adaptation, and playback drivers.

### 1.1 The Seven Realities Discovered in Testing

Through rigorous hardware-in-the-loop testing on Quest 2 (4XVR), Android TV / AirScreen, Chromecast Ultra, and DLNA renderers, seven foundational lessons govern this architecture:

1. **Format Dictates Playback, Not the Site**:
   - A video stream's playback success depends on its transport container, segment packaging, and codecs—not the origin website. Eporner H.264 (MPEG-TS segments) plays natively; Eporner AV1 (fragmented MP4 `#EXT-X-MAP` segments) fails on 4XVR's HLS playlist parser, even if fetched directly. Apple fMP4 H.264 fails identically. Treating sites as media types was a category error.
2. **Hardware Capabilities Must Be Measured, Never Assumed**:
   - The assumption that "Quest 2 cannot decode AV1" was empirically disproven. Quest 2 / 4XVR plays 1080p and 2160p60 AV1 video flawlessly when served as an MP4 file. The failure was solely in 4XVR's HLS playlist parser rejecting fMP4 segments.
3. **Hidden Fallbacks Conceal Root Causes**:
   - Previous designs concealed failures behind silent fallbacks: upstream CDN errors collapsed into bare `502 Bad Gateway` toasts; `_h264_sibling` silently reverted to original without notice. Fallbacks must be an explicit, pre-calculated ordered list, advanced only upon detected, logged failures.
4. **Renderers Report Failure Weakly Over Network Protocols**:
   - DLNA DMRs often report `PLAYING` for 10–20 seconds while buffering, then abruptly transition to `NO_MEDIA_PRESENT` or `STOPPED` with zero UPnP SOAP error codes. Failure detection cannot rely exclusively on receiver reports; it requires local observability (requests seen, bytes transferred, position progression).
5. **Direct CDN Handoff Is Blind**:
   - Pushing a raw CDN URL directly to a TV bypasses local compute (0% CPU/RAM), but deprives the Mac of telemetry. The strategy layer must explicitly declare its observability level; blind strategies require stricter transport-level health monitors.
6. **Network Transport Faults Sit Below Strategy Logic**:
   - Transient TCP connection resets (ISP filtering on CDN hosts) and 302 decoy redirects triggered by browser `Sec-Fetch-Site: cross-site` mismatches occur across all websites and strategies. Resilient retries and header fidelity belong in a shared, low-level HTTP fetch engine.
7. **Different Stream Shapes Require Different Tools**:
   - YouTube Live via Streamlink plays reliably on Cast receivers with low latency (`ll=1`), whereas yt-dlp's official master manifest frequently stalls. Conversely, YouTube VOD requires yt-dlp for adaptive DASH representation parsing and parallel segment downloading. Tools must be slotted where their specific strengths lie rather than applied globally.

---

## 2. Part I: Completed Implementations (Detailed Summaries & Architectural Record)

The following foundational subsystems have been fully designed, implemented, and verified in the codebase across commits `443d6ae` through `d8ab2fd`.

### 2.1 Platform Abstraction Layer (`core/platform.py`)
* **Objective**: Decouple OS-specific process management, child termination signals, keep-awake hooks, and filesystem security from application logic.
* **Architecture**:
  - `PlatformService` abstract base class with concrete implementations: `DarwinPlatformService`, `LinuxPlatformService`, `WindowsPlatformService`.
  - Process detachment: POSIX uses `start_new_session=True`; Windows uses `creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`.
  - Parent Death Signal: Linux configures `PR_SET_PDEATHSIG, SIGTERM` via `ctypes.CDLL("libc.so.6")` in `preexec_fn`; POSIX falls back to process groups.
  - OS Keep-Awake: macOS executes `caffeinate -d -w <pid>` in a daemon thread; Windows invokes `ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)`; Linux executes `systemd-inhibit` or `gnome-session-inhibit`.
  - Filesystem Permissions: Safe POSIX permissions (`0o600` for token and secrets, `0o700` for config directories) via `os.open(..., O_CREAT | O_WRONLY, 0o600)` and atomic rename.
* **Verification**: 100% test coverage in `tests/test_platform.py` simulating all OS variants.

### 2.2 Typed Configuration & Settings Subsystem (`config/settings.py`)
* **Objective**: Eliminate mutable global dictionaries and environment variable sprawl.
* **Architecture**:
  - `Settings` dataclass (`slots=True`) with strongly-typed fields:
    - Network: `bind_ip`, `control_port` (default 9988), `media_port` (default 8088), `port_retry_count` (20).
    - Media: `prefer_h264`, `max_bitrate`, `default_quality`, `transcode_threads`.
    - Paths: `config_dir` (`~/.streaming-lan-cast`), `logs_dir`, `tokens_file`, `cast_hosts_file`.
  - Hierarchical loading order: System Defaults $\to$ JSON Configuration File $\to$ Environment Variables (`SLC_*`) $\to$ CLI Flags.
  - Immutable runtime access via `get_settings()` with atomic update helpers.

### 2.3 Supervised Process Pipeline & Dynamic Port System (`core/pipeline.py`, `servers/base.py`)
* **Objective**: Prevent zombie background processes (`ffmpeg`, `yt-dlp`, `streamlink`) and eliminate port conflict failures.
* **Architecture**:
  - `MediaPipeline` context manager:
    - Tracks child `subprocess.Popen` instances and arbitrary cleanup callbacks.
    - Non-blocking stderr reader threads classified through `core/logging.py` (`BinaryStderrClassifier`).
    - Cascading termination: Dispatches `SIGTERM` (POSIX) / `CTRL_BREAK_EVENT` (Windows), waits 1.5s grace period, escalates to `SIGKILL` / `TerminateProcess`.
    - Automatically cleans up temporary directories created via `tempfile.mkdtemp`.
  - Dynamic Port Allocation (`servers/base.py`):
    - `find_available_port(start_port=8088, max_attempts=20)`: Probes local socket bind availability before starting HTTP servers.
    - Prevents `EADDRINUSE` crashes when multiple local servers run or previous sessions lag in teardown.

### 2.4 Structured Logging, Diagnostic Ring Buffer & Tail Server (`core/logging.py`, `control/server.py`)
* **Objective**: Provide low-overhead, high-visibility observability without polluting SSDs or console output with ffmpeg progress noise.
* **Architecture**:
  - `LogManager` with component-scoped loggers (`control`, `dlna`, `cast`, `hls_proxy`, `pipeline`).
  - Thread-safe in-memory ring buffer (default 1,000 entries) capturing structured log records with timestamps, log levels, and component tags.
  - `BinaryStderrClassifier`: Distinguishes benign binary tool banners (yt-dlp version, streamlink opening) from genuine errors (`403 Forbidden`, `ConnectionRefused`).
  - REST Control Endpoints:
    - `GET /logs/tail?limit=100&level=INFO`: Returns recent structured logs as JSON.
    - `GET /logs/config` & `POST /logs/config`: Dynamically adjusts runtime log level per component without daemon restarts.
  - Browser Extension Options UI: Real-time log viewer with live tailing and level filtering.

### 2.5 System Lifecycle Coordinator & Resilience Refactor (`core/lifecycle.py`)
* **Objective**: Guarantee reliable daemon shutdown and signal handling.
* **Architecture**:
  - `LifecycleCoordinator` managing application run states: `STARTING`, `RUNNING`, `STOPPING`, `STOPPED`.
  - Intercepts OS signals (`SIGINT`, `SIGTERM`, `SIGHUP`) across POSIX and Windows console control handlers.
  - `threading.Event` shutdown triggers replace laggy `time.sleep()` polling loops, achieving immediate ($< 10\text{ms}$) teardown response.
  - Stacked cleanup execution using Python's `contextlib.ExitStack`.

### 2.6 Modular File Splitting & Backward-Compatible Facades (`control/`, `utils/`, `core/enums.py`, `core/models.py`)
* **Objective**: Decompose monoliths (`control/server.py` at 1,084 lines, `utils.py` at 475 lines) into single-responsibility modules while maintaining 100% backward compatibility for all imports.
* **Architecture**:
  - `core/enums.py`: Strongly-typed `SourceKind`, `TransportProtocol`, `TransportState`, `TransportCapability`, and `QuirkFlag`.
  - `core/models.py`: Slot-optimized dataclasses (`ActionResponse`, `PlaybackStatus`, `CastSessionState`).
  - `control/`:
    - `server.py`: Slim HTTP routing dispatcher (`do_GET`, `do_POST`, CORS, auth).
    - `launcher.py`: Process detachment, environment management, log redirection, worker lifecycle.
    - `state.py`: `CastStateManager` thread-safe session lock and state tracker.
    - `qualities.py`: HLS quality ladder extraction and bitrate resolution.
  - `utils/`:
    - `process.py`: Process spawning, PID files, keep-awake, pdeathsig.
    - `network.py`: Subnet resolution (`lan_ip`), safe URL openers, title cleaning.
    - `security.py`: Token authentication, file permission hardening (`0o600`).
    - `utils.py` Facade: Re-exports all symbols from `utils/*` and `core.logging.log` with zero breaking changes.

### 2.7 Hermetic Test Suite Hardening
* **Objective**: Ensure the entire test suite runs rapidly, reliably, and offline without hitting live network endpoints or external devices.
* **Architecture**:
  - 103 unit tests executing across 14 test modules in ~3.3 seconds.
  - Zero external HTTP network dependencies: Mocked `urllib.request` and SSDP multicast sockets.
  - Zero pip dependencies: Strict adherence to Python standard library test fixtures.

### 2.8 Hardware Quirks, AV1 Reality & DLNA VOD Seeking (`core/profile.py`, `test_dlna_vod_seek.py`)
* **Objective**: Resolve hardware playback failures on Quest 2 (4XVR) and AirScreen.
* **Architecture**:
  - `DeviceProfile` & `DeviceProfileRegistry` (`core/profile.py`):
    - Added `"av1"` to Oculus Quest 4XVR profile after empirical verification of native 1080p/2160p60 AV1 playback.
    - Flagged `supports_demuxed_ts=False` on AirScreen to route around Chromium MSE missing TS demuxers.
    - Flagged `needs_clean_url=True` on Quest 4XVR to strip query strings from `.m3u8` URLs.
  - DLNA VOD Seeking (`test_dlna_vod_seek.py`):
    - Verified UPnP SOAP `Seek(Target=HH:MM:SS)` support on DLNA VOD handlers.
    - Validated HTTP 206 Partial Content range slicing across 1 MiB chunks.
  - Banned Full-File Spooling for HLS (`adapters/streamlink_pipe.py`):
    - Prevented `.m3u8` URLs from being routed to `VodSpool`, stopping multi-gigabyte disk spooling.
  - Graceful UPnP Stop (`control/server.py`):
    - Added 400ms grace period between UPnP `Stop` action and process tree termination, eliminating "Playback failed" toasts on 4XVR.

---

## 3. Part II: Active Architecture & Target System Design

This section preserves the comprehensive, unabridged architectural specifications for the remaining unification milestones.

```
┌────────────────────────────────────────────────────────────────────────┐
│ 1. SITE RESOLVERS (resolvers/)                                         │
│    generic (sniffer), youtube, twitch, kick                            │
│    Input: Page URL / sniffed requests                                  │
│    Output: Typed Source(s) (facts only, zero serving code)             │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│ 2. SOURCE SPECIFICATIONS (core/source.py)                              │
│    HlsSource | DashSource | FileSource | PipeSource                    │
│    Contains: container, codecs, segments, auth, refresh(), downloader  │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│ 3. STRATEGY SELECTOR & PREFLIGHT (core/selector.py)                    │
│    Input: (Source, DeviceCaps, Override)                               │
│    Evaluates: applies(), observability, cost, quirks                   │
│    Output: Ordered List of Strategies [StrategyA, StrategyB, ...]      │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│ 4. DELIVERY STRATEGIES (strategies/)                                   │
│    direct-url | proxied-hls | stitched-mp4 | dash-mpd | remux-hls      │
│    Shared Foundation: Fetch Layer + In-Memory SegmentCache             │
│    Serves media bytes; emits health telemetry (OK / Failing)           │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│ 5. TRANSPORT DRIVERS (drivers/player.py)                               │
│    DlnaPlayer (UPnP SOAP) | CastPlayer (Google Cast Protobuf)          │
│    Unified BaseRemotePlayer Contract; uniform PlaybackStatus           │
└────────────────────────────────────────────────────────────────────────┘
```

### 3.1 The Decoupled 5-Layer Taxonomy
1. **Site Resolvers (`resolvers/`)**: Ingests page context and network traffic. Produces typed `Source` instances with discovery facts (URLs, auth headers, token refresh hooks, alternate formats). Resolvers contain zero HTTP serving code.
2. **Media Sources (`core/source.py`)**: Immutable data models describing media streams without assuming how they will be delivered.
3. **Strategy Selector (`core/selector.py`)**: Pure deterministic evaluation taking `(Source, DeviceCaps, Override)` and generating a prioritized list of candidate strategies.
4. **Delivery Strategies (`strategies/`)**: Local serving engines responsible for serving byte streams to the receiver and reporting real-time operational health.
5. **Transport Drivers (`drivers/player.py`)**: Network protocol remotes managing device discovery, session setup, UPnP/Cast commands, and state telemetry.

### 3.2 The Unified `Source` Model (`core/source.py`)

All site resolvers emit one or more of four concrete `Source` models inheriting from a common base:

```python
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Callable, Any

@dataclass(slots=True)
class BaseSource:
    """Common metadata shared across all playable media sources."""
    title: str = ""
    resolver: str = "generic"
    auth_headers: Dict[str, str] = field(default_factory=dict)
    ip_bound: bool = False
    expires_at: Optional[float] = None
    refresh_fn: Optional[Callable[[], "BaseSource"]] = None
    downloader_fn: Optional[Callable[[str], Any]] = None
    alternates: List["BaseSource"] = field(default_factory=list)

@dataclass(slots=True)
class HlsSource(BaseSource):
    """HLS playlist presentation (Master or Media playlist)."""
    url: str = ""
    kind: str = "live"                   # "live", "vod", "event"
    segments: str = "ts"                 # "ts", "fmp4", "unknown"
    audio: str = "muxed"                 # "muxed", "separate_rendition"
    low_latency: bool = False            # True for LL-HLS or low-latency live
    dvr_urls: List[str] = field(default_factory=list)
    has_byterange: bool = False
    is_encrypted: bool = False

@dataclass(slots=True)
class DashSource(BaseSource):
    """Dynamic Adaptive Streaming over HTTP (DASH) presentation."""
    mpd_url: Optional[str] = None
    video_url: Optional[str] = None
    audio_url: Optional[str] = None
    video_index_range: Optional[str] = None
    audio_index_range: Optional[str] = None
    kind: str = "vod"                    # "vod", "live"
    vcodec: str = "h264"                 # "h264", "hevc", "av1", "vp9"
    acodec: str = "aac"                  # "aac", "opus"
    height: int = 1080

@dataclass(slots=True)
class FileSource(BaseSource):
    """Progressive monolithic media file."""
    url: str = ""
    size_bytes: Optional[int] = None
    mime_type: str = "video/mp4"
    faststart: bool = True               # True if moov box precedes mdat box
    vcodec: str = "h264"
    acodec: str = "aac"

@dataclass(slots=True)
class PipeSource(BaseSource):
    """Opaque byte stream produced by external CLI pipeline (stdout)."""
    command: List[str] = field(default_factory=list)
    container: str = "mpegts"
```

### 3.3 Hardware Receiver Truths & `DeviceCaps`

Receiver hardware capabilities are empirically established and modeled in `DeviceCaps`:

| Device / Profile | `hls_ts` | `hls_fmp4` | `file_fmp4` (Stitched) | Native Codecs | Range Slices | Needs Clean URL |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Oculus Quest (4XVR)** | **YES** | **NO** | **YES (Seekable)** | AVC, HEVC, AAC, **AV1** | 1 MiB slices | **YES** (`.m3u8` only) |
| **AirScreen (Google Cast)**| **NO** | **YES** | **YES** | AVC, AAC, VP9 | Continuous | NO |
| **AirScreen (DLNA DMR)**   | **YES** | **YES** | **YES** | AVC, AAC, VP9 | Continuous | NO |
| **Chromecast Ultra / with GTV**| **YES** | **YES** | **YES** | AVC, HEVC, VP9, AV1 | Dynamic | NO |
| **Generic DLNA TV**       | **YES** | **NO** | Device-specific | AVC, AAC | 1–4 MiB | Device-specific |

### 3.4 The Canonical Delivery Strategies Suite

Every delivery strategy is an isolated, testable unit implementing:
- `applies(source: BaseSource, caps: DeviceCaps) -> bool`
- `prepare() -> Tuple[str, str]` (local or direct URL, MIME type)
- `health() -> StrategyHealth` (`OK` or `FAILING(reason)`)
- `observability -> ObservabilityLevel` (`FULL`, `METRICS_ONLY`, `BLIND`)

#### Strategy 1: `direct-url` (Zero-Overhead Direct CDN Handoff)
- **Mechanism**: Passes the upstream CDN URL directly to the receiver over DLNA (`SetAVTransportURI`) or Cast (`LOAD`).
- **Prerequisites**: Media requires no non-standard headers (`auth_headers` is empty or receiver shares external IP for `ip_bound`); receiver container and codec support are verified.
- **Resource Cost**: 0% Mac CPU, 0 MB Mac RAM, 0 MB Mac Network Bandwidth.
- **Observability**: **BLIND** (Mac sees no media requests; relies exclusively on transport state polling).

#### Strategy 2: `proxied-hls` (Proxied Playlist with `SegmentCache` Read-Ahead)
- **Mechanism**: Local HTTP proxy rewrites M3U8 playlists to route segments through `http://{lan_ip}:{port}/seg?u=...`.
- **Segment Cache & Read-Ahead (`servers/segment_cache.py`)**:
  - Eliminates duplicate downloads caused by players making multiple 1 MiB Range requests for the same segment.
  - Maintains an in-memory LRU ring buffer of 4–8 segments.
  - Automatically prefetches segment $N+1$ and $N+2$ in the background upon request of segment $N$.
  - Single-flight fetch: If multiple HTTP Range requests hit the same segment simultaneously, only one upstream CDN request is dispatched; downstream clients receive slices from the shared buffer.
- **Observability**: **FULL** (Every playlist and segment request is observed, timed, and logged).

#### Strategy 3: `stitched-mp4` (Virtual Concatenated fMP4 for 4XVR / DLNA)
- **Mechanism**: Solves 4XVR's inability to parse fMP4 HLS playlists by synthesizing a virtual, continuous MP4 file (`http://{lan_ip}:{port}/video.mp4`).
- **Initialization & Measurement**:
  - Parses the `#EXT-X-MAP:URI="..."` initialization fragment (`ftyp` + `moov`).
  - Preflights segment sizes using 16 parallel HTTP `HEAD` / Range requests in ~7 seconds.
  - Constructs a virtual byte offset index table:
    $$\text{Offset}_k = \sum_{i=0}^{k-1} \text{Size}_i$$
- **Request Serving**:
  - Serves HTTP `206 Partial Content` with `Accept-Ranges: bytes`.
  - When 4XVR requests byte range $[A, B)$, the handler maps bytes to segment indices $S_{\text{start}} \dots S_{\text{end}}$ and fetches chunks through `SegmentCache`.
  - **Memory & Disk Footprint**: 0 MB disk spooling; entirely in-memory slice routing.

#### Strategy 4: `dash-mpd` (Split Audio/Video Manifest for Cast)
- **Mechanism**: Serves a dynamic local XML manifest (`http://{lan_ip}:{port}/live.mpd`) synthesizing separate audio and video representations for Google Cast / Shaka Player.
- **Prerequisites**: Source has split audio/video streams (e.g. YouTube VOD).

#### Strategy 5: `remux-hls` (On-the-fly Muxing for DLNA)
- **Mechanism**: Executes a lightweight `ffmpeg -c copy` process via `MediaPipeline` to multiplex separate audio and video elementary streams into an MPEG-TS container served over local HLS.
- **Prerequisites**: Receiver requires muxed media (DLNA) and codecs are TS-safe (H.264, AAC).

#### Strategy 6: `file-proxy` / `file-remux` (Progressive Files)
- **`file-proxy`**: Serves monolithic files through a local proxy with Range support and header replay.
- **`file-remux`**: If an MP4 file has its `moov` atom at the end of the file (blocking progressive streaming on Cast), runs `ffmpeg -movflags faststart` on the fly.

#### Strategy 7: `live-pipe` / `spool` (Last-Resort Piped Streams)
- **`live-pipe`**: Streams live stdout from `streamlink` or `yt-dlp` as chunked MPEG-TS to receivers lacking HLS.
- **`spool`**: Dedicated to non-seekable streams where full disk caching is unavoidable. **Explicitly banned for HLS playlists.**

---

### 3.5 Strategy Selection & Startup Health Failover Engine

#### Selection Matrix
The Strategy Selector constructs an ordered priority list at cast initialization:

| Source Type | Device | Prioritized Strategy Chain |
| :--- | :--- | :--- |
| **HlsSource** (TS, `auth=none`) | Oculus Quest (4XVR) | `1. direct-url` $\to$ `2. proxied-hls` |
| **HlsSource** (TS, with headers) | Oculus Quest (4XVR) | `1. proxied-hls` |
| **HlsSource** (fMP4, eporner AV1) | Oculus Quest (4XVR) | `1. stitched-mp4` $\to$ `2. transcode-h264` |
| **HlsSource** (fMP4) | Google Cast | `1. proxied-hls` (Shaka plays fMP4 natively) |
| **HlsSource** (Live) | DLNA TV without HLS | `1. live-pipe` |
| **DashSource** (YouTube VOD) | Google Cast | `1. dash-mpd` |
| **DashSource** (YouTube VOD) | Oculus Quest (4XVR) | `1. remux-hls` (H.264) $\to$ `remux-file` (AV1) |
| **FileSource** (Clean MP4) | Any DLNA / Cast | `1. direct-url` $\to$ `2. file-proxy` |

#### Failover Execution Rules
1. **Preflight Phase (Prior to Device Instruction)**:
   - If the top strategy fails preliminary sanity checks (e.g., source manifest unreachable, `HEAD` size probing failed, direct URL rejected by CDN), immediately advance to the next strategy in the list. The receiver never experiences a failed attempt.
2. **Startup Window (First 15–30 Seconds Post-Play)**:
   - **Observable Strategies**: Advance if 0 HTTP media requests are received within 15 seconds, or if requests arrive but playback position does not advance within 30 seconds.
   - **Blind Strategies (`direct-url`)**: Advance if DLNA reports `NO_MEDIA_PRESENT` or `STOPPED` within 30 seconds without an explicit user Stop action, or if playback position remains frozen at 0.
   - **Logging**: Every transition logs a structured record:  
     `strategy: direct-url failed (NO_MEDIA_PRESENT 9s after Play) -> advancing to proxied-hls`.
3. **Post-Startup Playback Lock**:
   - Following the 30-second startup window, automatic strategy switching is disabled. Mid-stream issues (e.g. expired tokens, transient CDN 403s) re-invoke `source.refresh_fn()` and re-push the URL at the current seek offset rather than thrashing the delivery mechanism.
4. **Manual Override**:
   - Setting a strategy via the Chrome Extension dropdown or `~/.streaming-lan-cast/dlna-hls-strategy` forces an explicit singleton list `[pinned_strategy]`, allowing isolated debugging.

---

### 3.6 Site Resolvers: Eliminating Exceptions for YouTube, Twitch, Kick

Site resolvers extract metadata and emit generic `Source` objects without implementing media serving logic.

#### A. Twitch Resolver (`resolvers/twitch.py`)
- Executes Streamlink resolution with ad-handling parameters.
- Emits:
  ```python
  HlsSource(
      url=resolved_m3u8,
      kind="live",
      low_latency=True,
      refresh_fn=lambda: resolve_twitch(url)
  )
  ```
- Handled generically by `proxied-hls` or `live-pipe`.

#### B. Kick Resolver (`resolvers/kick.py`)
- Resolves master HLS stream and scrapes DVR replay window URLs.
- Emits:
  ```python
  HlsSource(
      url=resolved_m3u8,
      kind="live",
      low_latency=True,
      dvr_urls=dvr_playlist_list,
      alternates=[fallback_source] if fallback_source else [],
      refresh_fn=lambda: resolve_kick(url)
  )
  ```
- Handled generically by `proxied-hls` with DVR time-shift support.

#### C. YouTube Resolver (`resolvers/youtube.py`)
YouTube's three lifecycle states map directly to generic `Source` types:

1. **State 1: Active Live Stream**:
   - Emits: Primary `HlsSource` resolved via Streamlink (low-latency live profile).
   - Alternate: Secondary `HlsSource` from yt-dlp official live master.
   - Delivery: Handled by `proxied-hls` (Cast & 4XVR both play streamlink live master reliably).
2. **State 2: Completed Live Stream (`was_live`, Post-Live Recording)**:
   - Emits: `HlsSource(kind="vod")` with `#EXT-X-ENDLIST`.
   - Delivery: Handled by `proxied-hls` or `stitched-mp4`.
3. **State 3: Standard VOD (Adaptive DASH Streams)**:
   - Uses `yt-dlp` to extract separate video and audio representations.
   - Selects codecs based on target `DeviceCaps` (prefers AV1 for 4XVR, H.264 for legacy DLNA, VP9/AV1 for Cast).
   - Emits:
     ```python
     DashSource(
         video_url=v_url,
         audio_url=a_url,
         video_index_range=v_idx,
         audio_index_range=a_idx,
         vcodec=codec,
         height=res,
         refresh_fn=lambda: refresh_ytdlp_tokens(video_id),
         downloader_fn=lambda dest: run_parallel_ytdlp(video_id, dest)
     )
     ```
   - Delivery:
     - Google Cast: Served by `dash-mpd`.
     - DLNA / 4XVR: Served by `remux-hls` (ffmpeg muxing into local TS playlist), utilizing `downloader_fn` in the background for instant seekability once cached.

---

### 3.7 Remote Playback Driver Unification (`drivers/player.py`)

Replaces ad-hoc `if kind == "cast": ... elif kind == "dlna": ...` branches with an object-oriented polymorphism model:

```python
from abc import ABC, abstractmethod
from typing import Set
from core.enums import TransportState, TransportCapability
from core.models import ActionResponse, PlaybackStatus

class BaseRemotePlayer(ABC):
    """Abstract contract for controlling remote display screens."""

    @property
    @abstractmethod
    def capabilities(self) -> Set[TransportCapability]:
        """Set of capabilities supported by this driver."""
        ...

    @abstractmethod
    def play(self) -> ActionResponse: ...

    @abstractmethod
    def pause(self) -> ActionResponse: ...

    @abstractmethod
    def seek(self, position_seconds: float) -> ActionResponse: ...

    @abstractmethod
    def stop(self) -> ActionResponse: ...

    @abstractmethod
    def set_volume(self, level: float) -> ActionResponse: ...

    @abstractmethod
    def get_status(self) -> PlaybackStatus: ...

class NullPlayer(BaseRemotePlayer):
    """Safe no-op player when no session is active, eliminating defensive null checks."""
    @property
    def capabilities(self) -> Set[TransportCapability]:
        return set()

    def play(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")
    def pause(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")
    def seek(self, position_seconds: float) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")
    def stop(self) -> ActionResponse:
        return ActionResponse(ok=True)
    def set_volume(self, level: float) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")
    def get_status(self) -> PlaybackStatus:
        return PlaybackStatus(state=TransportState.IDLE)
```

- `CastPlayer(BaseRemotePlayer)`: Wraps `pychromecast` media controller; advertises `PLAY_PAUSE`, `SEEK`, `SET_VOLUME`, `MUTE`, `PLAYBACK_RATE`.
- `DlnaPlayer(BaseRemotePlayer)`: Wraps UPnP SOAP `AVTransport:1` and `RenderingControl:1`; advertises `PLAY_PAUSE`, `SEEK`, `SET_VOLUME`, `MUTE`. Unsupported calls return `ActionResponse(ok=False, reason="UNSUPPORTED")` safely without raising exceptions.

---

## 4. Part III: Phased Implementation Roadmap & Concrete Action Items

The execution sequence is strictly ordered by dependency, ensuring each step is verifiable via unit tests and headset tests before advancing.

### Phase 1: Foundation Models & Capability Expansion
- [x] Create `helper/streaming_lan_cast/core/source.py` with `BaseSource`, `HlsSource`, `DashSource`, `FileSource`, `PipeSource`.
- [x] Expand `core/profile.py` with granular flags: `dlna_hls_fmp4`, `dlna_direct_hls`, `range_slice_bytes`.
- [x] Update `core/session.py` (`DeviceCaps`) to expose these flags.
- [x] Unit Tests: Verify serialization, validation, and profile resolution (`test_source_and_capabilities.py`).

### Phase 2: Shared Fetch Layer & In-Memory `SegmentCache`
- [x] Extract low-level HTTP client logic from `servers/hls_proxy.py` into `servers/fetch.py`:
  - Browser-identical headers (`Sec-Fetch-Mode`, `Sec-Fetch-Site: same-site`, `User-Agent`).
  - Transient network retry loop on connection reset / `ECONNRESET`.
  - Redirect handling and authentication replay.
- [x] Create `servers/segment_cache.py`:
  - Thread-safe ring buffer for media segments.
  - Read-ahead prefetching of segment $N+1$.
  - Single-flight deduplication of concurrent Range requests for the same segment.
- [x] Connect `SegmentCache` into `servers/hls_proxy.py`.
- [x] Unit Tests: Single-flight concurrent deduplication, range slicing, LRU eviction (`test_segment_cache.py`).

### Phase 3: Virtual Stitched MP4 Server (`servers/hls_stitch.py`)
- [x] Implement `servers/hls_stitch.py`:
  - Parse `#EXT-X-MAP` initialization fragment.
  - Multi-threaded segment length probing via HTTP `HEAD` / Range requests.
  - Cumulative byte offset table construction.
  - Virtual HTTP 206 Partial Content range server mapping byte requests to segment chunks.
- [x] Wire into `adapters/generic_hls.py` for DLNA receivers rejecting fMP4 playlists (4XVR).
- [x] Unit Tests: Range mapping math, multi-segment spanning, 206 Partial Content live serving (`test_hls_stitch.py`, `test_dlna_vod_seek.py`).

### Phase 4: Strategy Selector & Startup Health Failover Engine
- [x] Create `core/selector.py`:
  - Implements `select_strategies(source, caps, override)` returning prioritized candidate list.
  - Reads override from `~/.streaming-lan-cast/dlna-hls-strategy` or request parameters.
- [x] Unit Tests: Candidate list prioritization and override pinning (`test_strategy_selector.py`).

### Phase 5: Driver Unification (`drivers/player.py`)
- [x] Create `drivers/player.py` with `BaseRemotePlayer`, `CastPlayer`, `DlnaPlayer`, `NullPlayer`.
- [x] Unit Tests: Polymorphic actions, capability degradation, uniform telemetry (`test_remote_player.py`).

### Phase 6: Resolvers Package Restructuring (`resolvers/`)
- [x] Create `helper/streaming_lan_cast/resolvers/`:
  - `resolvers/base.py`: Base abstract resolver.
  - `resolvers/generic.py`: Classifies sniffed and direct URLs into `HlsSource`, `FileSource`, `DashSource`.
  - `resolvers/twitch.py`: Streamlink resolution to `HlsSource(live, low_latency=True)`.
  - `resolvers/kick.py`: Streamlink + DVR replay windows and fallback media to `HlsSource`.
  - `resolvers/youtube.py`: Resolves Live (streamlink + official master alternate) and VOD (DASH source with downloader hook).
  - `resolvers/registry.py`: Ordered `ResolverRegistry` dispatcher.
- [x] Unit Tests: Domain routing, live alternate extraction, DASH format selection (`test_resolvers.py`).

### Phase 7: Manifest AST Engine (`servers/manifest/`)
- [x] Declarative HLS AST parsing (`ast.py`), URL rewriting (`rewriter.py`), codec selection (`variants.py`), and key decryption proxy (`crypto.py`).
- [ ] Decompose remaining monolithic request routing in `servers/hls_proxy.py`.
  - `strategies/direct_url.py`
  - `strategies/proxied_hls.py`
  - `strategies/stitched_mp4.py`
  - `strategies/dash_mpd.py`
  - `strategies/remux_hls.py`
  - `strategies/file_proxy.py`
  - `strategies/live_pipe.py`
- [ ] Clean up obsolete adapter wrappers.

### Phase 7: Manifest AST Engine (`servers/manifest/`)
- [ ] Create `servers/manifest/ast.py`: Object-oriented parser and serializer for HLS manifests.
- [ ] Create `servers/manifest/rewriter.py`: Pure functional URL and token transformation.
- [ ] Create `servers/manifest/variants.py`: Quality ladder filter and codec selection.
- [ ] Decompose `servers/hls_proxy.py` from 1,894 lines to a lightweight ~200-line request dispatcher.

### Phase 8: Extension UI Live In-Flight Tuning
- [ ] Update `extension/popup.js` to query `/strategies` and display active strategy.
- [ ] Add runtime strategy switcher allowing on-the-fly switching while casting.
- [ ] Surface real-time telemetry (buffer health, read-ahead status, segment cache hits) in popup.

---

## 5. Part IV: Deferred Concerns & Edge Cases (Preserved Specifications)

These items are documented for future implementation once the core delivery engine unification is complete.

### 5.1 VPN & Multi-NIC Subnet Ambiguity (`lan_ip`)
* **Risk**: When a full-tunnel VPN (WireGuard, Tailscale, OpenVPN) is active, standard UDP routing socket probes return the virtual adapter IP (e.g. `100.64.x.x`). Local TVs on physical Wi-Fi (`192.168.50.x`) cannot connect to this address.
* **Specification**:
  - Enhance `utils/network.py:lan_ip(target_ip)`:
    1. Check `SLC_BIND_IP` environment variable override first.
    2. Probe standard UDP socket.
    3. Perform RFC 1918 private subnet match: Verify probed IP is in the same `/24` subnet as `target_ip`.
    4. If mismatched, enumerate network interfaces via `getifaddrs` / `socket.getaddrinfo` to find the physical interface matching the target subnet.

### 5.2 Localhost IPC Replacing Disk Polling Files
* **Risk**: Coordinating daemon and child processes via disk polling (`cast.pid`, `cast-error.json`, `cast-seek.json`) causes unnecessary SSD I/O and risks stale file state if a process is killed abruptly.
* **Specification**:
  - Migrate child-to-daemon communication to loopback HTTP status endpoints (`http://127.0.0.1:{media_port}/status`) or local UNIX domain sockets (`~/.streaming-lan-cast/ipc.sock`).
  - Child reports errors, position updates, and exit status directly via memory IPC.

### 5.3 Multi-Device Simultaneous Casting & Dynamic Session Scoping
* **Risk**: The current architecture enforces a single active cast session (`cast.pid`). Starting a stream to a second TV terminates the existing stream.
* **Specification**:
  - Introduce `session_id = uuid4()` assigned to each active cast.
  - Maintain active sessions in a concurrent session registry: `~/.streaming-lan-cast/sessions/{session_id}.json`.
  - Dynamic port allocation allows each session its own media server port (`8088`, `8089`, etc.).
  - Chrome Extension popup lists active targets with independent playback controls per screen.
