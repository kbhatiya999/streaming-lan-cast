# Unified Implementation Plan: Part 1 Abstractions

This is the definitive, single-source plan for Part 1 of the `streaming-lan-cast` architecture refactoring. It integrates all core abstractions, logging improvements, process supervision, cross-platform layer, DLNA VOD seeking, and driver unifications into an actionable roadmap.

---

## Architecture Overview

```mermaid
flowchart TD
    subgraph Layer1["1. Device Intelligence & Profiles (COMPLETED)"]
        DPR["DeviceProfileRegistry\n(core/profile.py)"] --> DC["DeviceCaps\n(core/session.py)"]
        WP["WatchPolicy\n(STRICT_LIVE / RELAXED_SEEKABLE)"] --> DC
        Quirks["QuirkFlag\n(DLNA_HLS_VOD, CLEAN_URL, RANGES)"] --> DPR
    end

    subgraph Layer2["2. Smart Logging (COMPLETED)"]
        LM["LogManager\n(core/logging.py)"]
        LM --> DLog["~/.streaming-lan-cast/logs/daemon.log\n(Daemon, discovery, control)"]
        LM --> CLog["~/.streaming-lan-cast/logs/cast.log\n(Active playback session)"]
        LM --> Ring["RingBufferHandler (200 lines)\n(Exposed via GET /logs/tail)"]
    end

    subgraph Layer3["3. Process & Port Supervision (COMPLETED)"]
        MP["MediaPipeline\n(core/pipeline.py)"]
        MP --> Drain["Non-Blocking Stderr Pipe Reader\n(Eliminates 64KB deadlock)"]
        MP --> Port["Dynamic Port Fallback\n(8088 -> 8089..8107 on TIME_WAIT)"]
        PLAT["Platform Abstraction Layer\n(core/platform.py)"] --> MP
    end

    subgraph Layer4["4. Remote Playback & Capabilities (ACTIVE)"]
        RP["RemotePlayer Interface\n(drivers/player.py)"]
        RP --> Cast["CastPlayer\n(pychromecast)"]
        RP --> DLNA["DlnaPlayer\n(UPnP SOAP & didl_hls)"]
        RP --> Null["NullPlayer\n(Safe zero-null fallback)"]
    end

    subgraph Layer5["5. Declarative Manifest Engine (UPCOMING)"]
        MAST["ManifestAST\n(servers/manifest/ast.py)"]
        MREW["servers/manifest/rewriter.py"]
        MVAR["servers/manifest/variants.py"]
        MCRY["servers/manifest/crypto.py"]
        HLSProxy["Slim servers/hls_proxy.py (~200 lines)"]
        MAST --> HLSProxy
    end
```

---

## Phase Breakdown & Status

### Phase 1: `DeviceProfile` & `DeviceProfileRegistry` [COMPLETED]
* **Status**: Completed in [`443d6ae`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/profile.py).
* **Summary**:
  * Created [`core/profile.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/profile.py) defining hardware quirks (`AirScreen` WebView demuxer limits, `4XVR` Quest clean URLs).
  * Auto-enriched [`core/session.py:DeviceCaps`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/session.py) with device profile intelligence.
  * Connected in [`cli.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/cli.py) for Cast and DLNA.

---

### Phase 2: Smart Logging Architecture (`LogManager`) [COMPLETED]
* **Status**: Completed in [`c908665`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/logging.py).
* **Summary**:
  * Created [`core/logging.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/logging.py) (`LogManager`, `ChromecastNoiseFilter`, `RateLimitFilter`, `BinaryStderrClassifier`, `RingBufferHandler`, `SafeRotatingFileHandler`).
  * Separated logs into `~/.streaming-lan-cast/logs/daemon.log` and `cast.log`.
  * Added `/logs/tail` and `/logs/config` control server endpoints.
  * Preserved 100% backward compatibility for all 173 `log()` call sites.

---

### Phase 2.5: Foundations, Modern Python Concepts & File Splitting [COMPLETED]
* **Status**: Completed in [`ee7b614`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/enums.py), [`1f93b62`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/launcher.py), [`9e7e382`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/utils/__init__.py).
* **Summary**:
  * Created [`core/enums.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/enums.py) (`SourceKind`, `TransportProtocol`, `TransportState`, `TransportCapability`, `QuirkFlag`).
  * Created [`core/models.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/models.py) (`ActionResponse`, `PlaybackStatus`, `CastSessionState`).
  * Split `control/server.py` into specialized modules: `launcher.py`, `state.py`, `qualities.py`, and slim `server.py`.
  * Modularized `utils/` junk-drawer into `process.py`, `network.py`, `security.py`, `state.py`, leaving `utils/__init__.py` as backward-compatible facade.

---

### Platform Abstraction Layer (`core/platform.py`) [COMPLETED]
* **Status**: Completed in [`680fc09`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/platform.py).
* **Summary**:
  * Created [`core/platform.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/platform.py) unifying OS divergence across macOS, Linux, and Windows.
  * Handlers: `DarwinPlatformHandler` (`caffeinate`, `start_new_session`), `LinuxPlatformHandler` (`PR_SET_PDEATHSIG`, `/proc`), `WindowsPlatformHandler` (`taskkill /T /F`, `tasklist`, `icacls`, `CREATE_NO_WINDOW`).
  * Eliminated scattered inline `if IS_WIN:` branches.

---

### Phase 3: `MediaPipeline` & Dynamic Port Fallback [COMPLETED]
* **Status**: Completed in [`8e76c09`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/pipeline.py).
* **Summary**:
  * Created [`core/pipeline.py:MediaPipeline`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/pipeline.py): Background non-blocking stderr drain threads preventing 64 KB pipe buffer deadlocks.
  * Escalated child process teardown (`SIGTERM` $\rightarrow$ 1.5s $\rightarrow$ `SIGKILL`) using `PLATFORM.terminate_process_tree`.
  * Context manager auto-cleanup of temporary directories.
  * Dynamic port fallback in [`utils/network.py:find_available_port`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/utils/network.py#L139) and [`servers/base.py:bind_server_with_fallback`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/servers/base.py#L42) (8088 $\rightarrow$ 8089..8107) eliminating `TIME_WAIT` crashes.
  * Refactored all source adapters to use dynamic port fallback and `MediaPipeline`.

---

### DLNA VOD Seek & Device-Aware Codec Negotiation [COMPLETED]
* **Status**: Completed in [`8df72ff`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/drivers/dlna.py).
* **Summary**:
  * Created `WatchPolicy` (`STRICT_LIVE` vs `RELAXED_SEEKABLE`) in [`core/profile.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/profile.py).
  * Added `can_dlna_hls_vod`, `requires_segment_ranges`, and `hls_mime_type` to `DeviceProfile`.
  * Added `didl_hls` (`http-get:*:application/vnd.apple.mpegurl:*`) in [`drivers/dlna.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/drivers/dlna.py#L71) allowing DLNA native scrubbing on 4XVR / Quest 2.
  * Implemented `_h264_sibling(url, hdr_map)` in [`adapters/generic_hls.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/adapters/generic_hls.py#L22): Auto-swaps AV1 sources to H.264 renditions for devices lacking hardware AV1 decoders.
  * Preserved fallback: Legacy DLNA TVs fall through to [`StreamlinkPipeAdapter`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/adapters/streamlink_pipe.py) (continuous MPEG-TS) with zero breakage.
  * Added `--profile` and `--force-hls` manual override flags for testing and experimental profile forcing.

---

### Phase 4: `RemotePlayer` & Unified Playback Drivers [ACTIVE]

#### 4.1 Objectives
* Eliminate all remaining `if kind == "cast": ... elif kind == "dlna": ...` branching in [`control/launcher.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/launcher.py#L169), [`control/server.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/server.py), and [`cli.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/cli.py).
* Expose explicit `TransportCapability` advertising (`PLAY_PAUSE`, `SEEK`, `SET_VOLUME`, `MUTE`, `PLAYBACK_RATE`).
* Return standard `ActionResponse(ok=bool, reason=str)` for all operations; unsupported actions degrade gracefully instead of raising unhandled exceptions.
* Provide `NullPlayer` as the default active player to eliminate defensive `if player is not None:` checks.
* Surface `last_error: ActionResponse` and active capabilities in `GET /status` for clear Chrome extension diagnostic reporting.
* Add control endpoints `/play`, `/pause`, `/seek` routing through `active_player`.

#### 4.2 Target Deliverables
* **`helper/streaming_lan_cast/drivers/player.py`**:
  * `BaseRemotePlayer(ABC)`: Standard contract (`play`, `pause`, `stop`, `seek`, `set_volume`, `set_muted`, `get_status`, `capabilities`).
  * `CastPlayer(BaseRemotePlayer)`: Wraps `pychromecast` with connection resiliency.
  * `DlnaPlayer(BaseRemotePlayer)`: Wraps UPnP SOAP AVTransport actions and `WatchPolicy`.
  * `NullPlayer(BaseRemotePlayer)`: Zero-null object fallback.
  * `create_player(kind, target, ...)`: Strategy factory.
* **Update `control/server.py` & `control/state.py`**:
  * Add `/play`, `/pause`, `/seek` endpoints routing through `state_mgr.active_player`.
  * Store and report `last_error` and `capabilities` in `GET /status`.
* **Update `cli.py`**:
  * Implement `run_player_session(args, player, session)` loop.
  * Refactor `run_proxy`, `run_cast`, `run_stop` to instantiate `player = create_player(...)`.
  * Add `--profile` and `--force-hls` CLI flags.

---

### Phase 5: Declarative `ManifestAST` Engine [UPCOMING]

#### 5.1 Objectives
* Decompose the 1,894-line monolith [`servers/hls_proxy.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/servers/hls_proxy.py) into a clean, testable package.
* Replace line-by-line regex string mutations with an object-oriented Abstract Syntax Tree.
* Safely rewrite segment and AES-128 key URLs without corrupting signed CDN query parameters.

#### 5.2 Target Deliverables
* `helper/streaming_lan_cast/servers/manifest/ast.py`: `HlsTag`, `HlsSegment`, `HlsVariant`, `ManifestAST`.
* `helper/streaming_lan_cast/servers/manifest/rewriter.py`: URI rewriter rules and replay header injection.
* `helper/streaming_lan_cast/servers/manifest/variants.py`: Bitrate ladder selection, codec filtering.
* `helper/streaming_lan_cast/servers/manifest/crypto.py`: AES-128 key fetching and cache proxying.
* `helper/streaming_lan_cast/servers/hls_proxy.py`: Slim HTTP proxy handler (~200 lines).

---

## Execution Order

1. **Step 1: Implement Phase 4 (`drivers/player.py` & Unified Drivers) [ACTIVE]**
2. **Step 2: Implement Phase 5 (`servers/manifest/` AST Engine & Decompose `hls_proxy.py`)**
3. **Step 3: Verification & Test Suite Expansion (Aiming for 45+ automated unit tests)**
4. **Step 4: Live Runtime Sync & Deployment**
