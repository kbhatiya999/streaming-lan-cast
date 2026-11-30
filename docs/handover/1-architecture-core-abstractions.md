# Handover 1: System Architecture and Core Abstractions

**Project:** `streaming-lan-cast`  
**Document Series:** Handover `1-**`  
**Scope:** High-Level Architecture, Subsystems, Core Abstractions, and Execution Lifecycles  

---

## 1. Executive Summary & Purpose

`streaming-lan-cast` is a local-area network (LAN) media streaming and casting engine. It allows media detected in a desktop browser (via a Manifest V3 Chrome Extension)—including HLS streams, MPEG-DASH manifests, progressive MP4/WebM videos, YouTube, Twitch, Kick, and direct files—to be cast to local network playback devices.

The system targets two primary transport protocols:
1. **Google Cast (Chromecast / Google TV / Android TV / Nest Hub)**: Communicates via TLS and Protocol Buffers over port 8009 (`pychromecast`).
2. **DLNA / UPnP AVTransport (Smart TVs, Set-Top Boxes, VR Headsets like Oculus Quest with 4XVR / Skybox)**: Communicates via UPnP SOAP control actions (`SetAVTransportURI`, `Play`, `Pause`, `Seek`, `Stop`) and SSDP device discovery.

### Guiding Architectural Principles

- **Player-Like Behavior ("Safe by Default")**: Upstream content providers and CDNs often rate-limit or ban automated downloaders. The system enforces strict pacing and browser-like request behavior. Network fetches never race ahead unbounded; they are governed by an active `Pacer` and `PlaybackClock` to match the renderer's consumption rate.
- **Privacy & VPN Protection**: By default, LAN playback devices (TVs, headsets) are not on the host computer's VPN tunnel. To prevent IP and DNS leakage, the engine acts as an authenticating reverse-proxy (`vpn_only = true`), fetching upstream content across the host's VPN and serving it strictly over LAN HTTP.
- **Receiver Intelligence & Quirks Normalization**: Physical playback hardware exhibits severe software quirks (e.g. Android WebView MSE failing on demuxed TS audio, Quest 4XVR choking on URL query strings or fMP4 playlists, Samsung Tizen 30s buffer limits). The engine decouples physical device intelligence (`DeviceProfile`, `DeviceCaps`) from the media delivery strategies.

---

## 2. High-Level Architecture

The system is organized into three distinct tiers:

```mermaid
flowchart TD
    subgraph Browser ["Tier 1: Browser Extension (Client / Sniffer)"]
        ExtBG["background.js (Web Request Sniffer)"]
        ExtUI["popup.js / options.html (User Controls & Presets)"]
    end

    subgraph Control ["Tier 2: Control Server Daemon (Port 9988)"]
        HTTPServer["HTTP REST Server (Authenticated via X-LanCast-Token)"]
        StateMgr["CastStateManager (Session State & Queue)"]
        Discovery["Discovery Service (SSDP / mDNS)"]
        Launcher["Worker Process Launcher (Process Supervisor)"]
        TuningStore["Tuning & Site Permissions ([site_allow], tuning.json)"]
    end

    subgraph Worker ["Tier 3: Cast Worker & Unified Media Engine"]
        Orchestrator["Core Orchestrator (core.orchestrator.cast_session)"]
        ResolverReg["Resolver Registry (YouTube, Twitch, Kick, Generic)"]
        StrategySel["Strategy Selector & Registry (strategies.select)"]
        PacerEngine["Pacer & PlaybackClock (Upstream Rate Limiting)"]
        FetchEngine["FetchClient & Response (Resilience, Impersonation, Headers)"]
        LocalHTTPD["ThreadingHTTPServer (Dynamic Local Reverse Proxy)"]
        RemotePlayer["RemotePlayer Driver (DlnaPlayer / CastPlayer)"]
    end

    subgraph Receivers ["LAN Playback Receivers"]
        Chromecast["Chromecast / Google TV (Cast V2)"]
        DLNA["DLNA / UPnP Renderer (Smart TV / Quest 4XVR)"]
    end

    ExtBG -->|"Sniffed media URLs & headers"| ExtUI
    ExtUI -->|"POST /cast, /stop, /options"| HTTPServer
    HTTPServer --> StateMgr
    HTTPServer --> Discovery
    HTTPServer --> TuningStore
    HTTPServer -->|"Spawns detached worker process"| Launcher
    Launcher -->|"python -m streaming-lan-cast-helper --managed"| Orchestrator

    Orchestrator --> ResolverReg
    Orchestrator --> StrategySel
    Orchestrator --> PacerEngine
    StrategySel --> LocalHTTPD
    LocalHTTPD --> FetchEngine
    FetchEngine --> PacerEngine
    Orchestrator --> RemotePlayer

    RemotePlayer -->|"SOAP AVTransport / 8009 Cast V2"| Receivers
    LocalHTTPD -->|"Local LAN HTTP Media Stream"| Receivers
```

### Tier 1: Chrome Extension (`extension/`)
- **Manifest V3 Architecture**: Operates in the browser without requiring elevated native host binary permissions.
- **Sniffing Engine (`background.js`)**: Intercepts outgoing `webRequest` streams matching media signatures (`.m3u8`, `.mpd`, video MIME types, chunked streams) and captures session replay headers (`Referer`, `Origin`, `User-Agent`, `Cookie`).
- **Interactive UI (`popup.js`, `options.html`)**: Allows target device selection, quality picking, live tuning, and strategy overrides.

### Tier 2: Control Server Daemon (`streaming_lan_cast.control.server`)
- Runs continuously on loopback `127.0.0.1:9988`.
- Authenticated via secure bearer token (`X-LanCast-Token`) stored in `~/.streaming-lan-cast/token` (file permission `0600`).
- Maintains continuous discovery cache of LAN renderers (`cached_devices()`).
- Exposes REST endpoints for casting, playback control, log streaming, settings, and device locks.
- Manages detached worker subprocess lifecycles (`launcher.spawn_proxy`).

### Tier 3: Unified Media Engine & Cast Worker (`streaming_lan_cast.core`)
- Runs as an independent worker process per casting session (`streaming-lan-cast-helper.py --managed ...`).
- Dynamically resolves media via `ResolverRegistry` (e.g. YouTube DASH, Twitch HLS, Kick, Generic).
- Negotiates the optimal delivery strategy against target hardware capabilities.
- Hosts an ephemeral local HTTP reverse proxy server (`ThreadingHTTPServer`) with automated port collision fallback.
- Enforces strict pacing and graceful transactional cleanup via `ExitStack`.

---

## 3. Core Abstractions Reference

The architecture is built upon twelve fundamental abstractions located under `helper/streaming_lan_cast/`.

### 3.1. `Source`, `Timeline`, and `Rendition` (`core/source.py`)
`Source` models the media to be delivered prior to transport negotiation:
- **`protocol`**: The underlying upstream media protocol (`"hls"`, `"dash"`, `"file"`, `"pipe"`).
- **`url`**: Primary resource URL.
- **`auth`**: Encapsulates `Auth(headers, cookies, token)` for upstream authenticated replay.
- **`timeline`**: `Timeline(kind="vod"|"live"|"clip", duration=float, window_s=float)`. Tells the player whether seeking is possible.
- **`renditions`**: `List[Rendition]`, each declaring format, resolution (`1080p`, `720p`), bandwidth, and codecs (`vcodec`, `acodec`).
- **`alternates`**: Fallback `Source` objects tried in sequence if the primary source fails.

### 3.2. `DeviceProfile` & `DeviceCaps` (`core/profile.py`, `core/session.py`)
Decouples receiver hardware and demuxer quirks from network protocols:
- **`DeviceProfile`**: Known device archetypes registered in `DeviceProfileRegistry`:
  - `AirScreen Receiver`: Needs single-stream TS (`hls_separate_audio=False`), max height 720p.
  - `Oculus Quest (4XVR / VR Player)`: Requires query-clean URLs (`needs_clean_url=True`), accepts AV1/HEVC, requires 1MB HTTP byte ranges, prefers single TS over playlist (`hls_prefer_ts=True`).
  - `Chromecast Hardware`: Full DASH and fMP4 support (`can_dash=True`, `hls_fmp4=True`).
  - `Samsung Tizen TV` & `LG webOS TV`: Require clean URLs, strict 30s buffer ceilings.
- **`DeviceCaps`**: Concrete runtime capabilities passed to strategies during negotiation. Evaluates model patterns, explicit profile overrides, and active transport protocol.

### 3.3. `Strategy` & `StrategyContext` (`strategies/base.py`, `strategies/__init__.py`)
A `Strategy` encapsulates how a `Source` is transformed into an HTTP stream playable by the receiver.

Every strategy implements:
```python
class Strategy:
    id: str               # e.g. "proxied-hls", "seekable-file", "dash-mpd"
    requests: str         # "player" | "reads-ahead" | "measures" | "downloads" | "outside-vpn"
    auto: bool            # True if participating in automated negotiation

    def accepts(self, src: Source, caps: DeviceCaps) -> Tuple[bool, str]:
        """Validates if strategy can deliver this source on this device."""

    def provides(self, src: Source) -> Provides:
        """Declares seek timeline (vod, window, none) and recast behavior."""

    def start(self, ctx: StrategyContext) -> Optional[MediaSession]:
        """Launches the media server/pipeline and returns an active session."""
```

#### The Strategy Registry Priority Order (`REGISTRY`):
1. **`TranscodeH264` (`transcode-h264`)**: On-the-fly FFmpeg video transcoding; triggered only when device codecs (`caps.vcodecs`) cannot decode source codecs (e.g. AV1/VP9 to H.264).
2. **`SeekableFile` (`seekable-file`)**: Merged strategy serving completed HLS (both fMP4/sidx and TS) as a single virtual seekable MP4/TS file via HTTP range requests.
3. **`DashMpd` (`dash-mpd`)**: Dynamic DASH manifest rewriting for DASH-capable receivers (Chromecast).
4. **`RemuxHls` (`remux-hls`)**: Remuxes separate video/audio DASH representations (e.g. YouTube 1080p AVC + AAC) into standard HLS for HLS-only renderers.
5. **`HlsTs` (`hls-ts`)**: Remuxes HLS into a continuous progressive MPEG-TS stream for DLNA receivers whose internal HLS demuxers fail.
6. **`ProxiedHls` (`proxied-hls`)**: Rewrites HLS playlists to route segment requests through the local proxy with authenticated header injection.
7. **`FileRemux` (`file-remux`)**: Faststart remuxer moving trailing `moov` atoms to the beginning of MP4 files for progressive playback on Chromecast.
8. **`FileProxy` (`file-proxy`)**: Paced byte-range reverse proxy for direct video files (MP4, WebM, MKV).
9. **`DirectUrl` (`direct-url`)**: Direct CDN URL handoff to the receiver (pinned only; refused if `vpn_only=True`).
10. **`LivePipe` (`live-pipe`)**: Standard input/output pipe remuxer for Streamlink live streams.

### 3.4. Request Tags & Site Permission System (`[site_allow]`)
To prevent anti-bot detection and traffic fingerprinting:
- Strategies declare a `requests` tag:
  - `"player"`: Requests strictly what the renderer demands at playback rate.
  - `"reads-ahead"`: Fetches faster than playback (e.g. transcoding buffers).
  - `"measures"`: Samples segments prior to playback (size sweeps).
  - `"downloads"`: Downloads entire files upfront.
  - `"outside-vpn"`: Bypasses local proxy; hands URL to the device.
- **Enforcement (`strategies.is_tag_allowed`)**:
  - Non-player tags (`reads-ahead`, `measures`, `downloads`) are disallowed on every site by default unless explicitly whitelisted in `config.ini` under `[site_allow]`:
    ```ini
    [site_allow]
    youtube.com = reads-ahead, downloads
    eporner.com = measures
    ```

### 3.5. `PlaybackClock` & `Pacer` (`core/pacer.py`)
A core architectural governor ensuring upstream fetches mimic real browser playback:
- **`PlaybackClock`**: Tracks the renderer's playback position in seconds:
  - Ingests periodic status reports from hardware drivers (`DLNA RelTime`, Cast `current_time`).
  - Extrapolates position monotonically between reports up to `STALE_S = 45.0s`.
  - Accurately adjusts across pause, buffering, and seek events.
- **`Pacer`**:
  - Enforces `max_ahead_s` window (default 180s, configurable via `[playback] max_ahead_s`).
  - Requests falling inside the window are admitted at line speed.
  - Requests exceeding the window are paused (`admit(sleep=True)`).
  - Continuous byte streams are rate-governed ("dripped") at `bitrate * 1.2` via `FetchResponse._pace()`.
- **`NullPacer`**: Test and metadata stub enforcing a strict `1 MB` response body ceiling to prevent runaway leaks during non-media fetches.

### 3.6. `MediaSession` & Lifecycle Management (`core/session.py`, `core/lifecycle.py`)
- Represents an active streaming session bound to a local HTTP server (`httpd`).
- Coordinates cleanup hooks via `add_cleanup(fn)`.
- Implements deterministic resource teardown: shuts down HTTP sockets, terminates FFmpeg/streamlink child process trees, removes temporary files, and flushes pacer metrics.

### 3.7. `RemotePlayer` Hierarchy (`drivers/player.py`)
Unifies remote device control across disparate protocols behind an abstract base class (`BaseRemotePlayer`):
- **`DlnaPlayer` (`drivers.dlna`)**: Communicates with UPnP AVTransport services using SOAP XML payloads. Converts standard player calls to `Play`, `Pause`, `Seek` (REL_TIME), `SetVolume`, and `Stop`.
- **`CastPlayer` (`drivers.cast`)**: Wraps `pychromecast` controller channel. Handles load requests, media status callbacks, volume adjustments, and namespace teardown.
- **`NullPlayer`**: Null object pattern for idle states, eliminating defensive `None` checks.
- Returns uniform `ActionResponse(ok=bool, reason=str)` and `PlaybackStatus(state, current_time, duration, volume, capabilities)`.

### 3.8. `FetchClient` & `FetchResponse` (`servers/fetch.py`)
The universal upstream HTTP client:
- Emulates modern browser network requests (`Sec-Fetch-Mode`, `Sec-Fetch-Site`, `User-Agent`).
- Implements TLS fingerprint impersonation fallback via `curl_cffi` when encountering HTTP 403/410 anti-bot blocks.
- Integrates directly with `Pacer`: all media body reads route through chunked pacing.

### 3.9. `CastStateManager` & `CastSessionState` (`control/state.py`, `core/models.py`)
Thread-safe session manager running inside the control daemon:
- Holds active session parameters, playlist queue (`AppendedPlaylist`), and active `RemotePlayer`.
- Implements transient stop protection (`stopping_until`): suppresses transient error states during intentional cast terminations.
- Tracks session epochs (`epoch`) to discard stale background title and metadata fetchers.
- Generates snapshot dictionaries conforming to `_CAST_SNAP_FIELDS` for Chrome extension polling.

### 3.10. `ResolverRegistry` (`resolvers/registry.py`)
Extensible registry for site-specific stream extractors:
- Resolvers: `YouTubeResolver`, `TwitchResolver`, `KickResolver`, and `GenericResolver`.
- Directs targets to appropriate extractors (e.g. `yt-dlp` format selection, Streamlink HLS/DASH extraction, or raw HTTP probing).

### 3.11. `AppLifecycle` & Security Sandbox (`core/lifecycle.py`, `config/paths.py`)
- Standardizes directory creation and permission enforcement:
  - Application home: `~/.streaming-lan-cast/` (`0700` permission).
  - Security token: `~/.streaming-lan-cast/token` (`0600` permission).
  - Log storage: `~/.streaming-lan-cast/logs/` with rotation.
- Precedence ordering: CLI flags > Environment variables (`SLC_*`) > `config.ini` > Built-in defaults.

---

## 4. End-to-End Casting Data Flow

```mermaid
sequenceDiagram
    autonumber
    actor User as User (Browser)
    participant Ext as Chrome Extension
    participant Daemon as Control Daemon (:9988)
    participant Worker as Cast Worker Process
    participant Target as Upstream Media CDN
    participant Device as LAN Renderer (TV/Quest)

    User->>Ext: Clicks "Cast" on detected stream
    Ext->>Daemon: POST /cast (X-LanCast-Token, url, media, headers)
    Daemon->>Daemon: Verify Auth Token & VPN Status
    Daemon->>Daemon: Probe stream & build Source object
    Daemon->>Worker: Spawn worker (launcher.spawn_proxy)
    Worker->>Worker: orchestrator.cast_session()
    Worker->>Worker: Resolve DeviceCaps & DeviceProfile
    Worker->>Worker: Select optimal Strategy from REGISTRY
    Worker->>Worker: Start ThreadingHTTPServer on LAN IP:Port
    Worker->>Device: SetAVTransportURI / Cast Load (Local Proxy URL)
    Worker->>Device: Play()
    Worker-->>Daemon: Publish session record (session.json)
    
    loop Playback & Paced Streaming
        Device->>Worker: HTTP GET /segment or byte-range
        Worker->>Worker: Pacer checks PlaybackClock window
        alt Inside max_ahead_s window
            Worker->>Target: FetchClient GET upstream chunk
            Target-->>Worker: Media data
            Worker-->>Device: HTTP 200/206 stream data
        else Ahead of playback
            Worker->>Worker: Throttle / Drip at bitrate * 1.2
            Worker-->>Device: Paced delivery
        end
        Device->>Worker: UPnP / Cast status poll (RelTime)
        Worker->>Worker: PlaybackClock.report(pos_s)
    end

    User->>Ext: Clicks "Stop"
    Ext->>Daemon: POST /stop
    Daemon->>Device: RemotePlayer.stop()
    Daemon->>Worker: Terminate process tree
    Worker->>Worker: MediaSession.cleanup() via ExitStack
```

---

## 5. Directory Layout & Module Responsibilities

```
helper/streaming_lan_cast/
├── cli.py                     # CLI entry points (run_cast, run_proxy, run_stop)
├── config/                    # Configuration, models, paths, and loader
│   ├── loader.py              # Ini config parser & settings resolver
│   ├── models.py              # Dataclasses for AppSettings, PlaybackSettings, etc.
│   └── paths.py               # Path discovery (slc_home, logs, tokens)
├── control/                   # Control daemon subsystem (port 9988)
│   ├── server.py              # HTTP REST handlers (/cast, /stop, /status, /tune)
│   ├── state.py               # CastStateManager session coordinator
│   ├── launcher.py            # Process launcher & supervisor
│   ├── discovery.py           # SSDP (UPnP) & mDNS (Cast) device discovery
│   ├── qualities.py           # Stream format, title, and rendition introspection
│   ├── tuning.py              # Strategy options schema & tuning preset store
│   └── updater.py             # Background auto-updater & version check
├── core/                      # Media engine core abstractions
│   ├── engine.py              # Pre-flight probe & media server preparation
│   ├── orchestrator.py        # Pipeline orchestrator (Source -> Strategy -> Session)
│   ├── session.py             # MediaSession & DeviceCaps models
│   ├── profile.py             # DeviceProfileRegistry & receiver quirks
│   ├── pacer.py               # PlaybackClock, Pacer, NullPacer rate governors
│   ├── source.py              # Source, Timeline, Rendition data models
│   ├── codecs.py              # Codec normalization, mapping, and compatibility
│   ├── lifecycle.py           # Directory initialization, permissions, config generation
│   ├── models.py              # ActionResponse, PlaybackStatus, CastSessionState
│   └── enums.py               # TransportProtocol, TransportState, QuirkFlag
├── drivers/                   # Hardware receiver communication
│   ├── player.py              # BaseRemotePlayer, DlnaPlayer, CastPlayer, NullPlayer
│   ├── dlna.py                # SOAP AVTransport/ConnectionManager implementation
│   └── cast.py                # pychromecast wrapper & cast namespace controller
├── media/                     # Stream probing & analysis
│   ├── probe.py               # Format and container introspection
│   └── renditions.py          # Quality selection algorithms
├── resolvers/                 # Origin site stream resolvers
│   ├── registry.py            # ResolverRegistry
│   ├── youtube.py             # YouTube DASH & client extraction
│   ├── twitch.py              # Twitch LL-HLS extraction
│   ├── kick.py                # Kick live extraction
│   └── generic.py             # Fallback generic probe resolver
├── servers/                   # Ephemeral HTTP streaming servers
│   ├── base.py                # ThreadingHTTPServer with port fallback
│   ├── fetch.py               # FetchClient, FetchResponse, browser impersonation
│   ├── file_vod.py            # Range-sliced file streaming
│   ├── hls_proxy.py           # Dynamic HLS playlist rewrite proxy
│   ├── hls_ts.py              # Continuous MPEG-TS remuxer pipeline
│   ├── seekable_file.py       # Unified seekable file server
│   └── live_pipe.py           # Live MPEG-TS streamlink pipe server
└── strategies/                # Delivery strategy implementations
    ├── base.py                # Strategy abstract base class & StrategyContext
    ├── __init__.py            # Strategy REGISTRY & selector
    ├── proxied_hls.py         # Proxied HLS strategy
    ├── seekable_file.py       # Seekable file strategy
    ├── dash_mpd.py            # DASH MPD strategy
    ├── hls_ts.py              # HLS to single TS stream strategy
    ├── transcode_h264.py      # Real-time FFmpeg H.264 transcode strategy
    ├── file_proxy.py          # Direct file proxy strategy
    └── direct_url.py          # Direct URL handoff strategy
```

---

## 6. Verification and Testing Foundations

The project maintains test suites under `tests/` executable via standard Python `unittest`:
```bash
# Execute core foundation tests
python3 -m unittest tests/test_foundations.py

# Execute remote player abstraction tests
python3 -m unittest tests/test_remote_player.py

# Execute pacer rate-limiting tests
python3 -m unittest tests/test_pacer.py

# Execute strategy negotiation tests
python3 -m unittest tests/test_strategies.py
```

Developer management scripts are provided in `.agents/skills/streaming-lan-cast/scripts/`:
- `daemon.py status`: Queries daemon health, auth token, and discovered devices.
- `probe-stream.py <url>`: Probes media formats and resolves candidate strategy routes without casting.
- `dlna_cmd.py status`: Queries active DLNA playback transport state, duration, and relative time.
